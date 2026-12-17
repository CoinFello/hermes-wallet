"""One gateway process, several Hermes profiles: nothing WalletConnect keeps
(the client and its saved sessions, the settings reader, the job tables, the
accounts cache) crosses from one profile to another, and background work runs
in the profile that started it.

Outside Hermes there is no profile scope, so a ContextVar stands in for it and
``coinfello_wc.home_key`` reads it, the way it reads Hermes's scope in a
gateway.
"""

from __future__ import annotations

import contextvars
import sys
import threading
import types

import pytest

import coinfello_accounts as accounts  # noqa: E402
import coinfello_core as core  # noqa: E402
import coinfello_wc as wc  # noqa: E402

HOME: contextvars.ContextVar[str] = contextvars.ContextVar("test_hermes_home", default="process")


@pytest.fixture
def profiles(monkeypatch):
    """``wc.home_key`` follows HOME; a fresh holder; managers are fakes."""
    monkeypatch.setattr(wc, "home_key", lambda: HOME.get())
    monkeypatch.delitem(sys.modules, wc._HOLDER, raising=False)
    monkeypatch.setattr(accounts, "_caches", {})
    yield
    sys.modules.pop(wc._HOLDER, None)


def _in(home: str, fn, *args):
    """Run ``fn`` as if inside the profile at ``home``."""
    context = contextvars.copy_context()

    def run():
        HOME.set(home)
        return fn(*args)

    return context.run(run)


class FakeManager:
    def __init__(self, store=None, **kwargs):
        self.store = store
        self.kwargs = kwargs
        self.closed = False

    def close(self):
        self.closed = True


def test_each_home_gets_its_own_client(profiles):
    a = _in("A", wc.get_manager, lambda: FakeManager())
    b = _in("B", wc.get_manager, lambda: FakeManager())
    assert a is not b
    assert _in("A", wc.current_manager) is a
    assert _in("B", wc.current_manager) is b
    # Dropping one profile's client leaves the other running.
    _in("A", wc.set_manager, None)
    assert a.closed and not b.closed
    assert _in("B", wc.current_manager) is b


def test_settings_are_read_from_the_profile_that_configured_them(profiles):
    _in("A", wc.configure, lambda key, default: "project-a" if key == "walletconnect_project_id" else default)
    _in("B", wc.configure, lambda key, default: "project-b" if key == "walletconnect_project_id" else default)
    assert _in("A", wc.project_id) == "project-a"
    assert _in("B", wc.project_id) == "project-b"
    # A profile that never configured one gets CoinFello's public id, not another profile's.
    assert _in("C", wc.project_id) == wc.DEFAULT_PROJECT_ID


def test_job_tables_are_per_home(profiles):
    _in("A", accounts._connect_jobs)["job-1"] = {"id": "job-1"}
    assert "job-1" in _in("A", accounts._connect_jobs)
    assert _in("B", accounts._connect_jobs) == {}
    assert _in("B", accounts._exec_jobs) == {}
    assert _in("B", accounts._external_intents) == {}


def test_accounts_cache_is_per_home(profiles, monkeypatch):
    monkeypatch.setattr(accounts, "supports_accounts", lambda: True)
    answers = {"A": "0x" + "a" * 40, "B": "0x" + "b" * 40}

    def list_accounts(name, args, timeout):
        address = answers[HOME.get()]
        return {"accounts": [{"address": address, "kind": accounts.KIND_PRIVY}], "default_account": address}

    monkeypatch.setattr(core, "call", list_accounts)
    assert _in("A", accounts.fetch_accounts)["default_account"] == answers["A"]
    # B asks within A's cache lifetime and still gets its own accounts.
    assert _in("B", accounts.fetch_accounts)["default_account"] == answers["B"]
    answers["A"] = "0x" + "c" * 40
    assert _in("A", accounts.fetch_accounts)["default_account"] == "0x" + "a" * 40  # cached
    _in("B", accounts.invalidate)
    assert _in("A", accounts.fetch_accounts)["default_account"] == "0x" + "a" * 40  # A's cache kept


def test_the_client_saves_sessions_to_the_home_that_created_it(profiles, monkeypatch):
    """The relay thread has no profile scope; saves still land in the creator's."""
    saved: list[tuple[str, dict]] = []
    monkeypatch.setattr(accounts, "save_walletconnect_state", lambda value: saved.append((HOME.get(), value)))
    monkeypatch.setattr(accounts, "load_walletconnect_state", lambda: {"home": HOME.get()})
    monkeypatch.setattr(wc, "WalletConnectManager", FakeManager)

    mgr = _in("A", accounts.manager)
    assert _in("A", accounts.manager) is mgr and _in("B", accounts.manager) is not mgr

    loaded: list[dict] = []
    relay = threading.Thread(target=lambda: (mgr.store.save({"sessions": 1}), loaded.append(mgr.store.load())))
    relay.start()
    relay.join(5)
    _in("B", mgr.store.save, {"sessions": 2})  # even when called from inside another profile
    assert saved == [("A", {"sessions": 1}), ("A", {"sessions": 2})]
    assert loaded == [{"home": "A"}]


def test_a_dropped_phone_session_clears_the_creating_homes_accounts(profiles, monkeypatch):
    monkeypatch.setattr(wc, "WalletConnectManager", FakeManager)
    mgr = _in("A", accounts.manager)
    for home in ("A", "B"):
        _in(home, lambda: accounts._cache().update(at=1e12, data={"home": home}))
    # The relay thread reports the session gone, outside any profile scope.
    gone = threading.Thread(target=mgr.kwargs["on_session_gone"], args=(["0x" + "1" * 40], "deleted"))
    gone.start()
    gone.join(5)
    assert _in("A", accounts._cache)["data"] is None
    assert _in("B", accounts._cache)["data"] == {"home": "B"}


def test_background_work_keeps_the_profile_that_started_it():
    seen: list[str] = []
    done = threading.Event()

    def work(tag):
        seen.append(f"{tag}:{HOME.get()}")
        done.set()

    _in("A", lambda: core.spawn(work, "connect", name="test-spawn"))
    assert done.wait(5)
    assert seen == ["connect:A"]


def test_an_older_process_wide_client_is_closed(monkeypatch):
    """A reload in the same process leaves no second writer of saved sessions."""
    old = FakeManager()
    legacy = types.ModuleType(wc._LEGACY_HOLDER)
    legacy.manager = old
    monkeypatch.setitem(sys.modules, wc._LEGACY_HOLDER, legacy)
    monkeypatch.delitem(sys.modules, wc._HOLDER, raising=False)
    try:
        wc.runtime("A")
        assert old.closed
        assert wc._LEGACY_HOLDER not in sys.modules
    finally:
        sys.modules.pop(wc._HOLDER, None)
