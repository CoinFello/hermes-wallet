"""The plugin's WalletConnect connection: one long-lived dApp client.

A ``SignClient`` (vendored walletconnect-py) runs on its own asyncio loop in
a daemon thread inside the Hermes gateway, started on first use. Routes and
agent tools call it from their own threads through the blocking methods
below, which hand the work to that loop and wait for it.

The client state (relay identity key + settled sessions, including each
session's symmetric key) is a secret: it is persisted through ``store``,
which the plugin backs with its 0600 plugin state, and restored on start, so
a gateway restart keeps every phone connected.

Nothing here talks to CoinFello; linking an address to the account and
recording transactions is ``coinfello_accounts``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterable, Protocol

from ._vendor.walletconnect.exceptions import (
    MissingProjectIdError,
    NoActiveSessionError,
    RelayError,
    SdkError,
    SessionDeletedError,
    SessionExpiredError,
    WalletConnectTimeoutError,
)
from ._vendor.walletconnect.constants import DEFAULT_RELAY_URL
from ._vendor.walletconnect.sign.client import SignClient
from ._vendor.walletconnect.sign.state import ClientState, Session
from ._vendor.walletconnect.types import Metadata, ProposalNamespace

log = logging.getLogger(__name__)

#: CoinFello's public Reown (WalletConnect) project id, the same one the web
#: app uses. Not a secret; overridable with the plugin setting
#: ``walletconnect_project_id``.
DEFAULT_PROJECT_ID = "3cbaa98606d97aff8c01dc5c9c772923"
#: Offered when the plugin knows no better: Ethereum, Optimism, BSC, Polygon,
#: Base, Arbitrum, Linea, Mantle.
DEFAULT_CHAINS: tuple[int, ...] = (1, 10, 56, 137, 8453, 42161, 59144, 5000)
METHODS: tuple[str, ...] = (
    "eth_sendTransaction", "personal_sign", "eth_signTypedData_v4", "wallet_switchEthereumChain",
)
EVENTS: tuple[str, ...] = ("chainChanged", "accountsChanged")
METADATA = {
    "name": "Hermes Wallet by CoinFello",
    "description": "Hermes Wallet by CoinFello: approve each transaction on your phone.",
    "url": "https://app.coinfello.com",
    "icons": ["https://app.coinfello.com/CoinFello-logo-noname.svg"],
}
#: How long the phone has to scan the code and approve (the library's pairing
#: URI lives five minutes too).
PAIRING_SECONDS = 300
#: How long one request (a signature, a transaction) waits for the phone.
REQUEST_SECONDS = 300.0
_TX_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SIGNATURE = re.compile(r"^0x[0-9a-fA-F]+$")


class StateStore(Protocol):
    def load(self) -> dict | None: ...

    def save(self, value: dict) -> None: ...


class WalletError(Exception):
    """A request to the phone did not produce a result.

    ``kind``: ``rejected`` (the person said no on the phone), ``timeout`` (no
    answer in time), ``cancelled`` (cancelled from Hermes), ``disconnected``
    (no live session for that address), ``unavailable`` (the WalletConnect
    relay could not be reached) or ``error``.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def classify(exc: BaseException) -> WalletError:
    """The ``WalletError`` for whatever the client raised."""
    if isinstance(exc, WalletError):
        return exc
    if isinstance(exc, (asyncio.CancelledError, concurrent.futures.CancelledError)):
        return WalletError("cancelled", "Cancelled in Hermes.")
    if isinstance(exc, SdkError):
        code = getattr(exc, "code", 0)
        text = str(exc) or exc.__class__.__name__
        if code in (4001, 5000, 5001, 5002, 5003) or "reject" in text.lower() or "denied" in text.lower():
            return WalletError("rejected", f"Rejected on the phone ({text}).")
        return WalletError("error", f"The wallet answered with an error: {text}")
    if isinstance(exc, (SessionDeletedError, SessionExpiredError, NoActiveSessionError)):
        return WalletError("disconnected", f"The phone wallet is no longer connected ({exc}).")
    if isinstance(exc, (WalletConnectTimeoutError, TimeoutError, concurrent.futures.TimeoutError)):
        return WalletError("timeout", "The phone did not answer in time.")
    if isinstance(exc, (RelayError, MissingProjectIdError, OSError)):
        return WalletError("unavailable", f"Could not reach WalletConnect: {exc}")
    return WalletError("error", f"{type(exc).__name__}: {exc}")


def _addresses(accounts: Iterable[str]) -> list[str]:
    """Distinct addresses of CAIP-10 ``eip155:<chain>:<address>`` accounts, in order."""
    seen: dict[str, str] = {}
    for account in accounts:
        parts = str(account).split(":")
        if len(parts) == 3 and parts[0] == "eip155" and parts[2].startswith("0x"):
            seen.setdefault(parts[2].lower(), parts[2])
    return list(seen.values())


def _chains(session: Session) -> list[int]:
    ns = session.namespaces.get("eip155") or {}
    chains = list(ns.get("chains") or []) or [
        ":".join(a.split(":")[:2]) for a in ns.get("accounts") or []
    ]
    out: list[int] = []
    for chain in chains:
        try:
            value = int(str(chain).split(":")[1])
        except (IndexError, ValueError):
            continue
        if value not in out:
            out.append(value)
    return out


def session_info(session: Session) -> dict:
    """What the plugin shows about a session; never its keys."""
    meta = session.peer_metadata or {}
    icons = meta.get("icons") or []
    return {
        "topic": session.topic,
        "wallet_name": str(meta.get("name") or "").strip()[:60] or "Mobile wallet",
        "wallet_url": str(meta.get("url") or ""),
        "wallet_icon": icons[0] if icons and isinstance(icons[0], str) else "",
        "addresses": _addresses(session.eip155_accounts),
        "chains": _chains(session),
        "methods": list((session.namespaces.get("eip155") or {}).get("methods") or []),
        "expiry": session.expiry,
    }


class WalletConnectManager:
    """Thread-safe facade over one ``SignClient`` on a private event loop."""

    def __init__(
        self,
        *,
        store: StateStore,
        project_id: str = DEFAULT_PROJECT_ID,
        chains: Iterable[int] = DEFAULT_CHAINS,
        relay_url: str = DEFAULT_RELAY_URL,
        metadata: dict | None = None,
        connect_timeout: float = float(PAIRING_SECONDS),
        request_timeout: float = REQUEST_SECONDS,
        on_session_gone: Callable[[list[str], str], None] | None = None,
    ) -> None:
        self.store = store
        self.project_id = project_id or DEFAULT_PROJECT_ID
        self.chains = tuple(dict.fromkeys(int(c) for c in chains)) or DEFAULT_CHAINS
        self.relay_url = relay_url
        self.metadata = dict(metadata or METADATA)
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.on_session_gone = on_session_gone
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: SignClient | None = None
        self._pairings: dict[str, dict] = {}
        #: lower-case address -> why its session ended (delete / expire).
        self.gone: dict[str, str] = {}

    # -- lifecycle -------------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._client is not None and self._loop is not None and not self._loop.is_closed()

    def start(self) -> None:
        """Start the loop and the client (idempotent), restoring saved sessions."""
        with self._lock:
            if self.started:
                return
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def run() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready.set)
                loop.run_forever()

            thread = threading.Thread(target=run, name="coinfello-walletconnect", daemon=True)
            thread.start()
            ready.wait(10)
            self._loop, self._thread = loop, thread
            try:
                asyncio.run_coroutine_threadsafe(self._boot(), loop).result(30)
            except BaseException:
                self._stop_loop()
                raise

    async def _boot(self) -> None:
        state = self._load_state()
        client = SignClient(
            self.project_id,
            metadata=Metadata.model_validate(self.metadata),
            relay_url=self.relay_url,
            state=state,
            on_state_change=self._persist,
            connect_timeout=self.connect_timeout,
            request_timeout=self.request_timeout,
            auto_extend=True,
        )
        client.on("session_delete", self._on_gone)
        client.on("session_expire", self._on_gone)
        self._client = client
        # Sessions expired while Hermes was off are already dropped (and
        # their session_expire fires on open); save the pruned state.
        if state is not None and len(state.sessions) != len(client.sessions):
            await self._persist(client.export_state())
        if client.sessions:
            try:
                await client.open()
            except Exception as exc:  # relay down: the sessions are kept; requests retry
                log.warning("WalletConnect: could not reach the relay yet: %s", exc)

    def close(self) -> None:
        with self._lock:
            if not self.started:
                return
            try:
                asyncio.run_coroutine_threadsafe(self._client.close(), self._loop).result(10)
            except Exception:
                pass
            self._stop_loop()

    def _stop_loop(self) -> None:
        loop, thread = self._loop, self._thread
        self._client = None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(5)
            loop.close()
        self._loop = self._thread = None

    def _call(self, make: Callable[[], Any], timeout: float = 30.0) -> Any:
        """Run ``make()`` (a coroutine factory) on the client loop and wait."""
        self.start()
        future = asyncio.run_coroutine_threadsafe(make(), self._loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    # -- persisted state ---------------------------------------------------------

    def _load_state(self) -> ClientState | None:
        try:
            raw = self.store.load()
        except Exception as exc:
            log.warning("WalletConnect: could not read saved sessions: %s", exc)
            return None
        if not raw:
            return None
        try:
            return ClientState.model_validate(raw)
        except Exception as exc:
            log.warning("WalletConnect: ignoring unreadable saved sessions: %s", exc)
            return None

    async def _persist(self, state: ClientState) -> None:
        try:
            self.store.save(json.loads(state.model_dump_json()))
        except Exception as exc:
            log.warning("WalletConnect: could not save sessions: %s", exc)

    def _on_gone(self, event: Any) -> None:
        session = event.session
        addresses = _addresses(session.eip155_accounts) if session is not None else []
        reason = "expired" if event.name == "session_expire" else "deleted"
        for address in addresses:
            self.gone[address.lower()] = reason
        if self.on_session_gone and addresses:
            try:
                self.on_session_gone(addresses, reason)
            except Exception as exc:
                log.warning("WalletConnect: session-gone callback failed: %s", exc)

    # -- sessions ----------------------------------------------------------------

    def sessions(self) -> list[dict]:
        """Every live session (``session_info``). Read from the saved state when
        the client has not started, so listing accounts never dials the relay."""
        if not self.started:
            state = self._load_state()
            if state is None:
                return []
            state.prune_expired()
            return [session_info(s) for s in state.sessions.values()]

        async def read() -> list[dict]:
            return [session_info(s) for s in self._client.sessions.values()]

        return self._call(read)

    def session_for(self, address: str) -> dict | None:
        wanted = str(address or "").lower()
        for info in self.sessions():
            if wanted in (a.lower() for a in info["addresses"]):
                return info
        return None

    def connected_addresses(self) -> set[str]:
        return {a.lower() for info in self.sessions() for a in info["addresses"]}

    def disconnect(self, address: str, reason: str = "Disconnected from Hermes") -> bool:
        """End the session holding ``address`` on both sides; False when none."""
        info = self.session_for(address)
        if info is None:
            return False
        topic = info["topic"]
        self._call(lambda: self._client.disconnect(reason, topic=topic))
        return True

    # -- pairing -----------------------------------------------------------------

    def begin_pairing(self) -> dict:
        """Propose a session on a fresh pairing; returns ``{id, uri, expires_at}``.

        The phone scans the URI; ``pairing(id)`` reports when it settles.
        """
        pairing_id = secrets.token_hex(8)
        namespace = ProposalNamespace(
            chains=[f"eip155:{c}" for c in self.chains], methods=list(METHODS), events=list(EVENTS)
        )

        async def propose() -> str:
            uri, task = await self._client.connect(optional_namespaces={"eip155": namespace})
            record = {
                "id": pairing_id, "uri": uri, "status": "waiting", "error": "",
                "created_at": time.time(), "expires_at": time.time() + PAIRING_SECONDS,
                "session": None, "task": task,
            }
            self._pairings[pairing_id] = record
            task.add_done_callback(lambda done: self._pairing_done(pairing_id, done))
            return uri

        uri = self._call(propose)
        return {"id": pairing_id, "uri": uri, "expires_at": time.time() + PAIRING_SECONDS}

    def _pairing_done(self, pairing_id: str, task: asyncio.Task) -> None:
        record = self._pairings.get(pairing_id)
        if record is None:
            return
        if task.cancelled():
            record.update(status="cancelled")
            return
        exc = task.exception()
        if exc is not None:
            error = classify(exc)
            status = {"timeout": "expired", "rejected": "rejected", "cancelled": "cancelled"}.get(error.kind, "failed")
            record.update(status=status, error=str(error))
            return
        info = session_info(task.result())
        for address in info["addresses"]:
            self.gone.pop(address.lower(), None)
        record.update(status="settled", session=info)

    def pairing(self, pairing_id: str) -> dict | None:
        """A pairing's ``{id, uri, status, error, session, expires_at}``;
        status is waiting, settled, rejected, expired, cancelled or failed."""
        if not self.started:
            return None

        async def read() -> dict | None:
            record = self._pairings.get(pairing_id)
            return None if record is None else {k: v for k, v in record.items() if k != "task"}

        return self._call(read)

    def cancel_pairing(self, pairing_id: str) -> bool:
        if not self.started:
            return False

        async def cancel() -> bool:
            record = self._pairings.get(pairing_id)
            if record is None:
                return False
            task = record.get("task")
            if task is not None and not task.done():
                task.cancel()
            record["status"] = "cancelled"
            return True

        return self._call(cancel)

    # -- requests to the phone ---------------------------------------------------

    def submit(self, address: str, method: str, params: Any, *, chain_id: int,
               timeout: float | None = None) -> concurrent.futures.Future:
        """Send one request to the phone holding ``address``; a Future for its answer.

        Raises ``WalletError('disconnected')`` when no live session has it.
        """
        info = self.session_for(address)
        if info is None:
            raise WalletError("disconnected", "That phone wallet is not connected to Hermes. Reconnect it in the CoinFello pane.")
        self.start()
        topic = info["topic"]
        return asyncio.run_coroutine_threadsafe(
            self._client.request(method, params, chain_id=f"eip155:{int(chain_id)}", topic=topic,
                                 timeout=timeout or self.request_timeout),
            self._loop,
        )

    def wait(self, future: concurrent.futures.Future, *, timeout: float | None = None,
             cancel: threading.Event | None = None) -> Any:
        """Block until the phone answers, ``cancel`` is set, or ``timeout``."""
        deadline = time.monotonic() + (timeout or self.request_timeout) + 5.0
        while True:
            if cancel is not None and cancel.is_set():
                future.cancel()
                raise WalletError("cancelled", "Cancelled in Hermes.")
            left = deadline - time.monotonic()
            if left <= 0:
                future.cancel()
                raise WalletError("timeout", "The phone did not answer in time.")
            try:
                return future.result(min(0.25, left))
            except concurrent.futures.TimeoutError:
                continue
            except BaseException as exc:  # the request's own error
                raise classify(exc) from None

    def personal_sign(self, address: str, message: str, *, timeout: float | None = None,
                      cancel: threading.Event | None = None) -> str:
        params = ["0x" + message.encode("utf-8").hex(), address]
        result = self.wait(self.submit(address, "personal_sign", params, chain_id=1, timeout=timeout),
                           timeout=timeout, cancel=cancel)
        if not isinstance(result, str) or not _SIGNATURE.match(result):
            raise WalletError("error", f"The wallet returned an unexpected signature: {result!r}")
        return result

    def send_transaction(self, address: str, chain_id: int, tx: dict, *, timeout: float | None = None,
                         cancel: threading.Event | None = None) -> str:
        """``eth_sendTransaction`` on ``eip155:<chain_id>``; the phone signs and
        broadcasts, and the transaction hash comes back."""
        call = {"from": address, "to": tx["to"], "data": tx.get("data") or "0x",
                "value": tx.get("value") or "0x0"}
        if tx.get("gas"):
            call["gas"] = tx["gas"]
        result = self.wait(
            self.submit(address, "eth_sendTransaction", [call], chain_id=chain_id, timeout=timeout),
            timeout=timeout, cancel=cancel,
        )
        if not isinstance(result, str) or not _TX_HASH.match(result):
            raise WalletError("error", f"The wallet returned an unexpected transaction hash: {result!r}")
        return result
