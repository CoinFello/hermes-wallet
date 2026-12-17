"""WalletConnect for Hermes Wallet: phone wallets that approve each transaction.

``manager.WalletConnectManager`` wraps the vendored walletconnect-py client
(``_vendor/walletconnect``, Apache-2.0, see ``_vendor/NOTICE``).

Hermes may import the plugin twice in one gateway process: as its package
(agent tools) and as plain top-level modules (the pane's routes, loaded from
``dashboard/plugin_api.py``). There must still be ONE WalletConnect client per
Hermes home (one relay connection, one writer of that profile's saved
sessions), so the runtimes live in a process-wide holder in ``sys.modules``
that both copies share, not in a module global.

A gateway can serve several Hermes profiles from one process, so the holder
keeps one runtime per Hermes home: its manager, its settings reader and its
job tables. Nothing in one profile's runtime (paired phones, session keys,
the relay identity key, settings) is visible to another profile.
"""

from __future__ import annotations

import sys
import threading
import types
from typing import Any, Callable

from .links import deep_links, qr_svg_data_uri
from .manager import (
    DEFAULT_CHAINS,
    DEFAULT_PROJECT_ID,
    METADATA,
    WalletConnectManager,
    WalletError,
    classify,
)

_HOLDER = "_coinfello_walletconnect_runtimes"
#: 0.4.0 to 0.5.0 kept ONE runtime per process under this name.
_LEGACY_HOLDER = "_coinfello_walletconnect_runtime"


def home_key() -> str:
    """The Hermes home the current call runs for, as a stable key.

    Empty outside Hermes (tests, a bare checkout), where there is one runtime.
    """
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return ""
    home = get_hermes_home()
    try:
        from hermes_constants import hermes_home_key
    except ImportError:  # Hermes releases before hermes_home_key
        return str(home)
    return hermes_home_key(home)


def _holder() -> types.ModuleType:
    holder = sys.modules.get(_HOLDER)
    if holder is None:
        fresh = types.ModuleType(_HOLDER)
        fresh.runtimes = {}
        fresh.lock = threading.Lock()
        holder = sys.modules.setdefault(_HOLDER, fresh)
        if holder is fresh:
            _retire_legacy_holder()
    return holder


def _retire_legacy_holder() -> None:
    """Close a process-wide client an older copy of the plugin left running
    (a reload in the same process), so it stops writing saved sessions."""
    legacy = sys.modules.pop(_LEGACY_HOLDER, None)
    manager = getattr(legacy, "manager", None)
    if manager is not None:
        try:
            manager.close()
        except Exception:
            pass


def runtime(key: str | None = None) -> types.SimpleNamespace:
    """The WalletConnect runtime of one Hermes home (default: the current one):
    ``manager``, ``config_reader``, ``tables`` (job tables by name) and ``lock``."""
    key = home_key() if key is None else key
    holder = _holder()
    with holder.lock:
        found = holder.runtimes.get(key)
        if found is None:
            found = types.SimpleNamespace(key=key, manager=None, config_reader=None, tables={},
                                          lock=threading.RLock())
            holder.runtimes[key] = found
        return found


def table(name: str, factory: Callable[[], Any], key: str | None = None) -> Any:
    """A job table (connect jobs, phone executions, ...) of one Hermes home."""
    found = runtime(key)
    with found.lock:
        if name not in found.tables:
            found.tables[name] = factory()
        return found.tables[name]


def configure(config_reader: Callable[[str, Any], Any] | None) -> None:
    """Remember how to read this profile's plugin settings (``ctx.get_config``)."""
    runtime().config_reader = config_reader


def setting(key: str, default: Any = None) -> Any:
    reader = runtime().config_reader
    if reader is None:
        return default
    try:
        value = reader(key, default)
    except Exception:
        return default
    return default if value in (None, "") else value


def project_id() -> str:
    """Plugin setting ``walletconnect_project_id``, else CoinFello's public id."""
    return str(setting("walletconnect_project_id", DEFAULT_PROJECT_ID)).strip() or DEFAULT_PROJECT_ID


def get_manager(factory: Callable[[], WalletConnectManager], key: str | None = None) -> WalletConnectManager:
    """This Hermes home's manager, created by ``factory`` on first use."""
    found = runtime(key)
    with found.lock:
        if found.manager is None:
            found.manager = factory()
        return found.manager


def current_manager(key: str | None = None) -> WalletConnectManager | None:
    return runtime(key).manager


def set_manager(manager: WalletConnectManager | None, key: str | None = None) -> None:
    """Replace (or drop, with None) this Hermes home's manager; closes the old one."""
    found = runtime(key)
    with found.lock:
        old, found.manager = found.manager, manager
    if old is not None and old is not manager:
        try:
            old.close()
        except Exception:
            pass


__all__ = [
    "DEFAULT_CHAINS", "DEFAULT_PROJECT_ID", "METADATA", "WalletConnectManager", "WalletError",
    "classify", "configure", "current_manager", "deep_links", "get_manager", "home_key", "project_id",
    "qr_svg_data_uri", "runtime", "set_manager", "setting", "table",
]
