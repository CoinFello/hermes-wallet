"""WalletConnect for Hermes Wallet: phone wallets that approve each transaction.

``manager.WalletConnectManager`` wraps the vendored walletconnect-py client
(``_vendor/walletconnect``, Apache-2.0, see ``_vendor/NOTICE``).

Hermes may import the plugin twice in one gateway process: as its package
(agent tools) and as plain top-level modules (the pane's routes, loaded from
``dashboard/plugin_api.py``). There must still be ONE WalletConnect client per
process (one relay connection, one writer of the saved sessions), so the
manager lives in a process-wide holder in ``sys.modules`` that both copies
share, not in a module global.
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

_HOLDER = "_coinfello_walletconnect_runtime"


def _holder() -> types.ModuleType:
    holder = sys.modules.get(_HOLDER)
    if holder is None:
        holder = types.ModuleType(_HOLDER)
        holder.manager = None
        holder.config_reader = None
        holder.lock = threading.Lock()
        sys.modules[_HOLDER] = holder
    return holder


def configure(config_reader: Callable[[str, Any], Any] | None) -> None:
    """Remember how to read plugin settings (``ctx.get_config``)."""
    _holder().config_reader = config_reader


def setting(key: str, default: Any = None) -> Any:
    reader = _holder().config_reader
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


def get_manager(factory: Callable[[], WalletConnectManager]) -> WalletConnectManager:
    """The process's manager, created by ``factory`` on first use."""
    holder = _holder()
    with holder.lock:
        if holder.manager is None:
            holder.manager = factory()
        return holder.manager


def current_manager() -> WalletConnectManager | None:
    return _holder().manager


def set_manager(manager: WalletConnectManager | None) -> None:
    """Replace (or drop, with None) the process's manager; closes the old one."""
    holder = _holder()
    with holder.lock:
        old, holder.manager = holder.manager, manager
    if old is not None and old is not manager:
        try:
            old.close()
        except Exception:
            pass


__all__ = [
    "DEFAULT_CHAINS", "DEFAULT_PROJECT_ID", "METADATA", "WalletConnectManager", "WalletError",
    "classify", "configure", "current_manager", "deep_links", "get_manager", "project_id",
    "qr_svg_data_uri", "set_manager", "setting",
]
