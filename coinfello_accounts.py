"""Accounts, modes and phone wallets (WalletConnect) for Hermes Wallet.

A signed-in CoinFello account can hold several wallets ("accounts"):

- the CoinFello Wallet via Privy (``kind: coinfello_privy``): CoinFello's
  server signs for it, as before;
- phone wallets connected with WalletConnect (``kind: walletconnect``):
  linked to the account with one ``personal_sign`` on the phone, read and
  prepared for by the server, signed and broadcast by the phone.

Everything here is feature-detected from the server's ``tools/list``
(``list_accounts``, ``start_wallet_link``, ``set_wallet_mode``,
``record_external_execution``, and the ``account`` argument on each read or
trade tool), so the plugin keeps working against servers without them: there
the only account is the CoinFello wallet and nothing new is offered.

Mode changes and unlinking are pane-only (no agent tool calls them), and a
raise to Automation Mode is approved by the human in their own browser.

Hermes may load the plugin twice in one process (package + top-level
modules); state that both copies must see (the WalletConnect client, phone
connect jobs, phone executions, intents prepared for a phone) lives in the
process-wide holder in ``coinfello_wc``, one runtime per Hermes home, so a
gateway serving several profiles never mixes their phones, jobs or accounts.
"""

from __future__ import annotations

import contextvars
import re
import threading
import time
from typing import Any, Callable

try:  # package import inside Hermes; plain import in tests
    from . import coinfello_core as core
    from . import coinfello_venues as venues
    from . import coinfello_wc as wc
    from .coinfello_state import load_walletconnect_state, save_walletconnect_state
except ImportError:  # pragma: no cover
    import coinfello_core as core  # type: ignore[no-redef]
    import coinfello_venues as venues  # type: ignore[no-redef]
    import coinfello_wc as wc  # type: ignore[no-redef]
    from coinfello_state import load_walletconnect_state, save_walletconnect_state  # type: ignore[no-redef]

PRIVY_LABEL = "CoinFello Wallet via Privy"
PHONE_LABEL = "Mobile wallet"
KIND_PRIVY = "coinfello_privy"
KIND_PHONE = "walletconnect"
MODES = ("manual", "automation")
MODE_LABELS = {"manual": "Manual Mode", "automation": "Automation Mode"}
MODE_HELP = {
    "manual": "Nothing moves without your approval for that transaction.",
    "automation": (
        "Your automations and strategies can run on their own, within your daily "
        "limit. Trades your agent proposes still ask you first."
    ),
}
PHONE_MANUAL_ONLY = (
    "Phone wallets sign every transaction on your phone, so they only support Manual Mode."
)
NEEDS_UPDATE = "Using another wallet here needs a CoinFello server update."
LINK_SIGNATURE_NOTE = (
    "Your phone will ask for one signature to link this wallet to your CoinFello "
    "account. It moves no funds and gives no spending permission."
)
#: How long a list_accounts answer is reused.
ACCOUNTS_TTL_SECONDS = 15.0
#: How long one transaction waits for the phone, and then for its receipt.
PHONE_SECONDS = 300.0
RECEIPT_SECONDS = 240.0
RECEIPT_POLL_SECONDS = 3.0
_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")

#: list_accounts answers, one cache per Hermes home (``wc.home_key()``).
_caches: dict[str, dict[str, Any]] = {}
_cache_lock = threading.Lock()


def _cache(key: str | None = None) -> dict[str, Any]:
    """This Hermes home's accounts cache. Call with ``_cache_lock`` held."""
    return _caches.setdefault(wc.home_key() if key is None else key, {"at": 0.0, "data": None})


# -- capabilities --------------------------------------------------------------

def supports_accounts() -> bool:
    return core.supports("list_accounts")


def can_connect_wallet() -> bool:
    return all(core.supports(t) for t in ("list_accounts", "start_wallet_link", "complete_wallet_link"))


def can_change_mode() -> bool:
    return core.supports("set_wallet_mode") and core.supports("get_mode_change")


def can_unlink() -> bool:
    return core.supports("unlink_wallet")


def can_trade_from_phone() -> bool:
    return core.supports("record_external_execution")


# -- the WalletConnect client --------------------------------------------------

def _chains() -> tuple[int, ...]:
    """The chains CoinFello supports (the plugin's public RPC table), offered
    as optional namespaces so the phone approves the ones it has."""
    chains = tuple(sorted(venues.RPC_URLS)) if getattr(venues, "RPC_URLS", None) else ()
    return chains or wc.DEFAULT_CHAINS


class _Store:
    """The saved WalletConnect sessions of the Hermes home that created the
    manager. The relay thread calls ``load``/``save`` outside any profile
    scope, so the creating call's context (its profile scope) is captured here
    and each call runs in a copy of it: the sessions are read from and written
    to that profile's plugin state, never to whichever profile is current."""

    def __init__(self) -> None:
        self._context = contextvars.copy_context()

    def load(self):
        return self._context.copy().run(load_walletconnect_state)

    def save(self, value):
        self._context.copy().run(save_walletconnect_state, value)


def manager() -> "wc.WalletConnectManager":
    """This Hermes home's WalletConnect client (created, not yet connected)."""
    key = wc.home_key()

    def on_session_gone(addresses: list[str], reason: str) -> None:
        invalidate(key)

    return wc.get_manager(lambda: wc.WalletConnectManager(
        store=_Store(), project_id=wc.project_id(), chains=_chains(),
        on_session_gone=on_session_gone,
    ), key=key)


def _phone_addresses() -> set[str]:
    try:
        return manager().connected_addresses()
    except Exception:
        return set()


# -- accounts ------------------------------------------------------------------

def short(address: str) -> str:
    address = str(address or "")
    return f"{address[:6]}…{address[-4:]}" if len(address) > 14 else address


def invalidate(key: str | None = None) -> None:
    """Drop the cached accounts of one Hermes home (default: the current one)."""
    with _cache_lock:
        _cache(key).update(at=0.0, data=None)


def _privy_only() -> dict:
    """Servers without accounts: the session's one wallet."""
    address = (core.load_state().get("wallet_address") or "").strip()
    accounts = [{
        "address": address, "kind": KIND_PRIVY, "label": PRIVY_LABEL, "mode": None,
        "modes_supported": [], "mode_is_default": True, "linked_at": None,
    }] if address else []
    return {"accounts": accounts, "default_account": address, "supported": False}


def fetch_accounts(*, refresh: bool = False) -> dict:
    """``{accounts, default_account, supported}`` from ``list_accounts``
    (cached briefly), or the single CoinFello wallet on older servers."""
    if not supports_accounts():
        return _privy_only()
    key = wc.home_key()
    with _cache_lock:
        cached = _cache(key)
        fresh = cached["data"] is not None and time.monotonic() - cached["at"] < ACCOUNTS_TTL_SECONDS
        if fresh and not refresh:
            return cached["data"]
    result = core.call("list_accounts", {}, timeout=20.0)
    if not isinstance(result, dict) or not isinstance(result.get("accounts"), list):
        raise RuntimeError(core._text(result))
    accounts = [a for a in result["accounts"] if isinstance(a, dict) and _ADDRESS.match(str(a.get("address") or ""))]
    default = str(result.get("default_account") or "")
    if not default:
        default = next((a["address"] for a in accounts if a.get("kind") == KIND_PRIVY), "")
    data = {"accounts": accounts, "default_account": default, "supported": True}
    with _cache_lock:
        _cache(key).update(at=time.monotonic(), data=data)
    return data


def _same(a: Any, b: Any) -> bool:
    return bool(a) and bool(b) and str(a).lower() == str(b).lower()


def active_address(data: dict | None = None) -> str:
    """The active account: the stored choice while it is still an account,
    else the default (the CoinFello wallet)."""
    data = data if data is not None else fetch_accounts()
    chosen = core.load_state().get("active_account") or ""
    if chosen and any(_same(chosen, a["address"]) for a in data["accounts"]):
        return next(a["address"] for a in data["accounts"] if _same(chosen, a["address"]))
    return data["default_account"]


def decorate(account: dict, *, active: str, default: str, phones: set[str],
             wallet_names: dict[str, str] | None = None) -> dict:
    """An account as the pane and the agent see it."""
    kind = account.get("kind")
    phone = kind == KIND_PHONE
    modes = [m for m in account.get("modes_supported") or [] if m in MODES]
    connected = (str(account["address"]).lower() in phones) if phone else True
    label = account.get("label") or (PHONE_LABEL if phone else PRIVY_LABEL)
    if kind == KIND_PRIVY:
        label = PRIVY_LABEL
    out = {
        "address": account["address"],
        "short_address": short(account["address"]),
        "kind": kind,
        "label": label,
        "mode": account.get("mode"),
        "mode_label": MODE_LABELS.get(account.get("mode") or "", ""),
        "modes_supported": modes,
        "mode_is_default": bool(account.get("mode_is_default")),
        "linked_at": account.get("linked_at"),
        "is_active": _same(account["address"], active),
        "is_default": _same(account["address"], default),
        "connected": connected,
        "status": "connected" if connected else "disconnected",
    }
    if phone:
        out["wallet_name"] = (wallet_names or {}).get(str(account["address"]).lower()) or label
        out["automation_disabled_reason"] = PHONE_MANUAL_ONLY
        if not connected:
            out["status_note"] = (
                "Not connected to Hermes right now: balances and activity still show, "
                "but trading needs you to reconnect the phone."
            )
    return out


def _wallet_names() -> dict[str, str]:
    try:
        sessions = manager().sessions()
    except Exception:
        return {}
    return {a.lower(): s["wallet_name"] for s in sessions for a in s["addresses"]}


def accounts_model(*, refresh: bool = False) -> dict:
    """Every account, decorated, with the active one and what the server offers."""
    data = fetch_accounts(refresh=refresh)
    active = active_address(data)
    phones = _phone_addresses() if data["supported"] else set()
    names = _wallet_names() if data["supported"] else {}
    accounts = [decorate(a, active=active, default=data["default_account"], phones=phones,
                         wallet_names=names) for a in data["accounts"]]
    model: dict[str, Any] = {
        "ok": True,
        "supported": data["supported"],
        "accounts": accounts,
        "default_account": data["default_account"],
        "active_account": active,
        "can_connect_wallet": data["supported"] and can_connect_wallet(),
        "can_change_mode": data["supported"] and can_change_mode(),
        "can_unlink": data["supported"] and can_unlink(),
        "can_trade_from_phone": data["supported"] and can_trade_from_phone(),
        "mode_help": MODE_HELP,
        "link_note": LINK_SIGNATURE_NOTE,
    }
    pending = core.load_state().get("pending_mode_change")
    if isinstance(pending, dict) and pending.get("change_id"):
        model["pending_mode_change"] = {k: pending.get(k) for k in ("account", "mode", "approval_url", "expires_at")}
    if not model["can_connect_wallet"]:
        model["connect_unavailable_reason"] = "Connecting a phone wallet needs a CoinFello server update."
    return model


def resolve(account: Any = None, data: dict | None = None) -> dict:
    """The account dict for ``account`` (an address; None = the active one).

    Raises ValueError for an address that is not one of the user's accounts.
    """
    data = data if data is not None else fetch_accounts()
    wanted = str(account or "").strip() or active_address(data)
    for item in data["accounts"]:
        if _same(item["address"], wanted):
            return item
    if not data["supported"] and wanted and not data["accounts"]:
        return {"address": wanted, "kind": KIND_PRIVY, "label": PRIVY_LABEL}
    raise ValueError(
        "That address is not one of your CoinFello accounts. Connect it first "
        "(coinfello_accounts lists them)."
    )


def is_phone(account: dict | None) -> bool:
    return bool(account) and account.get("kind") == KIND_PHONE


def with_account(tool: str, payload: dict, account: Any = None) -> dict:
    """``payload`` plus ``account`` when it must be sent.

    The default account (the CoinFello wallet) is never sent: omitting it is
    today's behaviour on every server. Another account is sent only to a
    server whose schema for ``tool`` declares ``account``; on any other server
    the call is refused here rather than silently reading the wrong wallet.
    """
    payload = dict(payload)
    explicit = str(account or "").strip()
    chosen = (core.load_state().get("active_account") or "").strip()
    if not explicit and not chosen:
        return payload  # nothing chosen: today's call, no capability probe
    data = fetch_accounts()
    target = resolve(explicit or None, data)
    if _same(target["address"], data["default_account"]) or (not data["supported"] and target.get("kind") == KIND_PRIVY):
        return payload
    if not core.accepts_param(tool, "account"):
        raise RuntimeError(NEEDS_UPDATE)
    payload["account"] = target["address"]
    return payload


def set_active(address: str) -> dict:
    """Choose the active account (pane header picker)."""
    data = fetch_accounts(refresh=True)
    target = resolve(address, data)
    core.save_state({"active_account": "" if _same(target["address"], data["default_account"]) else target["address"]})
    return accounts_model()


# -- modes (pane only) -----------------------------------------------------------

def _account_from(result: dict) -> dict | None:
    account = result.get("account") if isinstance(result, dict) else None
    return account if isinstance(account, dict) else None


def change_mode(account: str, mode: str) -> dict:
    """Manual applies at once; Automation returns a browser approval link.

    Never offered to the agent: only the pane calls this.
    """
    if not can_change_mode():
        raise RuntimeError("Changing modes needs a CoinFello server update.")
    if mode not in MODES:
        raise ValueError("mode is manual or automation")
    data = fetch_accounts(refresh=True)
    target = resolve(account, data)
    if mode not in (target.get("modes_supported") or []):
        raise ValueError(PHONE_MANUAL_ONLY if is_phone(target) else f"{MODE_LABELS[mode]} is not available for this wallet.")
    result = core.call("set_wallet_mode", {"account": target["address"], "mode": mode}, timeout=20.0)
    if not isinstance(result, dict):
        raise RuntimeError(core._text(result))
    if result.get("status") == "approval_required" and result.get("approval_url"):
        core.save_state({"pending_mode_change": {
            "change_id": result.get("change_id") or "", "approval_url": result["approval_url"],
            "account": target["address"], "mode": mode, "expires_at": result.get("expires_at"),
        }})
        return {
            "ok": True, "status": "approval_required", "approval_url": result["approval_url"],
            "change_id": result.get("change_id"), "expires_at": result.get("expires_at"),
            "user_message": (
                f"To turn on {MODE_LABELS[mode]} for {target.get('label') or PRIVY_LABEL}, approve it on "
                "CoinFello in your browser. The link expires in 10 minutes."
            ),
        }
    invalidate()
    if result.get("status") != "applied":
        raise RuntimeError(core._text(result))
    # A lower mode cancels any raise still waiting for the browser.
    pending = core.load_state().get("pending_mode_change")
    if isinstance(pending, dict) and _same(pending.get("account"), target["address"]):
        core.save_state({"pending_mode_change": None})
    return {"ok": True, "status": "applied", "account": _account_from(result),
            "user_message": f"{MODE_LABELS[mode]} is on for {target.get('label') or PRIVY_LABEL}."}


def poll_mode_change() -> dict:
    pending = core.load_state().get("pending_mode_change")
    if not isinstance(pending, dict) or not pending.get("change_id"):
        return {"ok": True, "status": "none"}
    result = core.call("get_mode_change", {"change_id": pending["change_id"]}, timeout=20.0)
    if not isinstance(result, dict):
        raise RuntimeError(core._text(result))
    status = result.get("status") or "expired"
    if status == "pending":
        return {"ok": True, "status": "pending"}
    core.save_state({"pending_mode_change": None})
    invalidate()
    messages = {
        "approved": f"{MODE_LABELS.get(pending.get('mode'), 'The new mode')} is on.",
        "denied": "The change was denied. The mode is unchanged.",
        "expired": "The approval link expired. The mode is unchanged.",
        "cancelled": "The change was cancelled. The mode is unchanged.",
    }
    return {"ok": True, "status": status, "account": _account_from(result),
            "user_message": messages.get(status, messages["expired"])}


def cancel_mode_change() -> dict:
    core.save_state({"pending_mode_change": None})
    return {"ok": True}


# -- connecting a phone (WalletConnect pairing -> link signature) -----------------

def _shared(name: str, factory: Callable[[], Any]) -> Any:
    """A job table of the current Hermes home, shared by both copies of the plugin."""
    return wc.table(name, factory)


def _connect_jobs() -> dict:
    return _shared("connect_jobs", dict)


def _public_connect(job: dict) -> dict:
    keys = ("id", "status", "uri", "qr_svg", "deep_links", "expires_at", "wallet_name", "addresses",
            "linked", "current", "error", "user_message", "link_note")
    return {"ok": True, **{k: job.get(k) for k in keys}}


def start_connect(*, surface: str = "desktop") -> dict:
    """Begin connecting a phone wallet: a pairing URI + QR + wallet links.

    In the background, once the phone approves the connection, each new
    address is linked with one personal_sign on the phone. Nothing is linked
    without the phone.
    """
    if not core.signed_in():
        raise core.NotSignedIn(core.sign_in_message())
    if not can_connect_wallet():
        raise RuntimeError("Connecting a phone wallet needs a CoinFello server update.")
    try:
        pairing = manager().begin_pairing()
    except Exception as exc:
        error = wc.classify(exc)
        raise RuntimeError(f"Could not start WalletConnect: {error}") from None
    job: dict[str, Any] = {
        "id": pairing["id"], "status": "waiting", "uri": pairing["uri"],
        "qr_svg": wc.qr_svg_data_uri(pairing["uri"]), "deep_links": wc.deep_links(pairing["uri"]),
        "expires_at": pairing["expires_at"], "wallet_name": "", "addresses": [], "linked": [],
        "current": "", "error": "", "link_note": LINK_SIGNATURE_NOTE,
        "cancel": threading.Event(),
        "user_message": (
            "Scan the code with your phone's wallet app (MetaMask, Rainbow, Trust, Coinbase "
            "Wallet, Rabby, Zerion, ...) and approve the connection. " + LINK_SIGNATURE_NOTE
        ),
    }
    _connect_jobs()[job["id"]] = job
    core.spawn(_run_connect, job, name="coinfello-wc-connect")
    return _public_connect(job)


def _run_connect(job: dict) -> None:
    mgr = manager()
    cancel: threading.Event = job["cancel"]
    session = None
    try:
        while not cancel.is_set():
            pairing = mgr.pairing(job["id"]) or {}
            status = pairing.get("status")
            if status == "settled":
                session = pairing.get("session") or {}
                break
            if status in ("rejected", "expired", "cancelled", "failed"):
                job.update(status=status, error=pairing.get("error") or "",
                           user_message={
                               "rejected": "The connection was declined on the phone. Nothing was linked.",
                               "expired": "The code expired before the phone connected. Nothing was linked; start again.",
                               "cancelled": "Cancelled. Nothing was linked.",
                           }.get(status, f"The phone could not connect: {pairing.get('error') or status}. Nothing was linked."))
                return
            time.sleep(0.25)
        if cancel.is_set():
            job.update(status="cancelled", user_message="Cancelled. Nothing was linked.")
            return
        _link_session(job, mgr, session, cancel)
    except Exception as exc:  # never leave the pane waiting on a dead job
        job.update(status="failed", error=str(exc), user_message=f"Connecting the wallet failed: {exc}")
    finally:
        invalidate()
        if job["status"] in ("failed", "cancelled", "rejected_signature") and session and not job["linked"]:
            # A connection that linked nothing is of no use: end it on the phone too.
            for address in session.get("addresses") or []:
                try:
                    mgr.disconnect(address, "Not linked")
                except Exception:
                    pass
                break


def _link_session(job: dict, mgr, session: dict, cancel: threading.Event) -> None:
    job.update(status="linking", wallet_name=session.get("wallet_name") or PHONE_LABEL,
               addresses=list(session.get("addresses") or []))
    data = fetch_accounts(refresh=True)
    known = {a["address"].lower(): a for a in data["accounts"]}
    for address in job["addresses"]:
        if cancel.is_set():
            job.update(status="cancelled", user_message="Cancelled. Wallets already linked stay linked.")
            return
        existing = known.get(address.lower())
        if existing is not None:
            if existing.get("kind") == KIND_PRIVY:
                continue  # the CoinFello wallet itself is already an account
            job["linked"].append(address)  # reconnecting a linked wallet: no new signature
            continue
        job.update(status="signing", current=address)
        challenge = core.call("start_wallet_link", {"address": address, "wallet_name": job["wallet_name"][:60]},
                              timeout=20.0)
        if not isinstance(challenge, dict) or not challenge.get("message") or not challenge.get("challenge_id"):
            raise RuntimeError(core._text(challenge))
        try:
            signature = mgr.personal_sign(address, challenge["message"], timeout=PHONE_SECONDS, cancel=cancel)
        except wc.WalletError as exc:
            if exc.kind == "cancelled":
                job.update(status="cancelled", user_message="Cancelled. Wallets already linked stay linked.")
            elif exc.kind == "rejected":
                job.update(status="rejected_signature", error=str(exc), user_message=(
                    "You declined the link signature on your phone, so the wallet was not linked. "
                    "Nothing moved. Start again from Add wallet when you're ready."))
            else:
                job.update(status="failed", error=str(exc), user_message=(
                    f"The phone did not sign the link request ({exc}). Nothing was linked."))
            return
        core.call("complete_wallet_link", {"challenge_id": challenge["challenge_id"], "signature": signature},
                  timeout=30.0)
        job["linked"].append(address)
    invalidate()
    if not job["linked"]:
        job.update(status="failed", user_message="That phone shared no wallet that could be linked.")
        return
    names = ", ".join(short(a) for a in job["linked"])
    job.update(status="done", current="", user_message=(
        f"{job['wallet_name']} ({names}) is connected. Pick it in the account menu to use it; "
        "every transaction from it is confirmed on your phone."))


def connect_status(job_id: str) -> dict:
    job = _connect_jobs().get(str(job_id or ""))
    if job is None:
        raise ValueError("Unknown or finished wallet connection; start again.")
    return _public_connect(job)


def cancel_connect(job_id: str) -> dict:
    job = _connect_jobs().get(str(job_id or ""))
    if job is None:
        return {"ok": True, "status": "cancelled"}
    job["cancel"].set()
    try:
        manager().cancel_pairing(job["id"])
    except Exception:
        pass
    if job["status"] in ("waiting", "linking", "signing"):
        job.update(status="cancelled", user_message="Cancelled. Nothing more will be linked.")
    return _public_connect(job)


def disconnect_phone(address: str) -> dict:
    """End the WalletConnect session (the wallet stays linked; reads keep working)."""
    target = resolve(address)
    if not is_phone(target):
        raise ValueError("Only phone wallets connect over WalletConnect.")
    ended = manager().disconnect(target["address"], "Disconnected in Hermes")
    invalidate()
    return {"ok": True, "disconnected": ended,
            "user_message": "Disconnected. The wallet stays on your CoinFello account for balances; reconnect it to trade."}


def unlink(address: str) -> dict:
    """Remove a phone wallet from the CoinFello account (pane only)."""
    if not can_unlink():
        raise RuntimeError("Removing a wallet needs a CoinFello server update.")
    target = resolve(address)
    if not is_phone(target):
        raise ValueError("The CoinFello wallet cannot be removed.")
    try:
        manager().disconnect(target["address"], "Removed in Hermes")
    except Exception:
        pass
    core.call("unlink_wallet", {"address": target["address"]}, timeout=20.0)
    if _same(core.load_state().get("active_account"), target["address"]):
        core.save_state({"active_account": ""})
    invalidate()
    return {"ok": True, "unlinked": True}


# -- intents prepared for a phone --------------------------------------------------

def _external_intents() -> dict:
    return _shared("external_intents", dict)


def _int(value: Any) -> int:
    return int(str(value), 0) if isinstance(value, str) else int(value)


def remember_external(intent_id: str, result: dict, *, account: dict) -> dict | None:
    """Keep the transactions of an intent the server built for a phone wallet
    (``signing: external``); None for an intent the server signs."""
    if not isinstance(result, dict) or result.get("signing") != "external":
        return None
    txs = []
    for tx in result.get("transactions") or []:
        if not isinstance(tx, dict) or not _ADDRESS.match(str(tx.get("to") or "")):
            raise RuntimeError("CoinFello returned a transaction without a valid destination.")
        txs.append({
            "chain_id": _int(tx.get("chain_id")), "to": tx["to"], "data": tx.get("data") or "0x",
            "value": tx.get("value") or "0x0", "gas": tx.get("gas") or None,
            "purpose": str(tx.get("purpose") or "transaction"),
        })
    if not txs:
        raise RuntimeError("CoinFello returned no transactions to sign.")
    address = result.get("account") or account["address"]
    names = _wallet_names()
    entry = {
        "intent_id": intent_id, "account": address, "transactions": txs,
        "wallet_name": names.get(str(address).lower()) or account.get("label") or PHONE_LABEL,
        "description": str(result.get("description") or "").strip(),
        "expires_at": result.get("expires_at"), "stored_at": time.time(),
    }
    store = _external_intents()
    for key in [k for k, v in store.items() if time.time() - v["stored_at"] > 3600]:
        store.pop(key, None)
    store[intent_id] = entry
    return entry


def external_intent(intent_id: str) -> dict | None:
    return _external_intents().get(str(intent_id or ""))


def phone_count_text(entry: dict) -> str:
    n = len(entry["transactions"])
    return f"You will confirm {n} transaction{'s' if n != 1 else ''} in {entry['wallet_name']} on your phone."


# -- executing on the phone --------------------------------------------------------

def _exec_jobs() -> dict:
    return _shared("exec_jobs", dict)


def _receipt(chain_id: int, tx_hash: str) -> dict | None:
    """The receipt from the plugin's public RPC for that chain; None while pending."""
    try:
        result = venues._rpc(chain_id, "eth_getTransactionReceipt", [tx_hash])
    except venues.LookupFailed:
        return None
    return result if isinstance(result, dict) else None


#: Replaced in tests.
receipt_reader: Callable[[int, str], dict | None] = _receipt


def _wait_receipt(chain_id: int, tx_hash: str, cancel: threading.Event, timeout: float) -> str:
    """``mined``, ``reverted``, ``cancelled`` or ``unknown`` (no receipt in time)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel.is_set():
            return "cancelled"
        receipt = receipt_reader(chain_id, tx_hash)
        if receipt:
            return "reverted" if str(receipt.get("status")).lower() in ("0x0", "0") else "mined"
        cancel.wait(RECEIPT_POLL_SECONDS)
    return "unknown"


def _public_exec(job: dict) -> dict:
    keys = ("id", "intent_id", "status", "index", "total", "account", "wallet_name", "sent", "not_sent",
            "recorded", "record_error", "error", "user_message", "transaction_hashes", "explorer_urls",
            "ok", "phase")
    out = {k: job.get(k) for k in keys}
    out["ok"] = bool(job.get("ok"))
    return out


def start_external(intent_id: str, *, wait: bool) -> dict:
    """Send an approved phone intent's transactions, one at a time.

    ``wait=False`` (the pane) returns the job at once; poll ``exec_status``.
    ``wait=True`` (the agent, after Hermes' approval) blocks until done.
    """
    entry = external_intent(intent_id)
    if entry is None:
        raise ValueError("Unknown phone intent: prepare it again.")
    mgr = manager()
    if mgr.session_for(entry["account"]) is None:
        # Fail fast: never wait on a phone that is not connected.
        raise RuntimeError(
            f"{entry['wallet_name']} ({short(entry['account'])}) is not connected to Hermes, so nothing "
            "was sent. Reconnect it in the CoinFello pane (Add wallet > Mobile wallet), then prepare again."
        )
    _external_intents().pop(intent_id, None)  # one run per intent
    job: dict[str, Any] = {
        "id": intent_id, "intent_id": intent_id, "status": "running", "phase": "phone",
        "index": 0, "total": len(entry["transactions"]), "account": entry["account"],
        "wallet_name": entry["wallet_name"], "sent": [], "not_sent": [], "recorded": False,
        "record_error": "", "error": "", "user_message": "", "ok": False, "cancel": threading.Event(),
    }
    _exec_jobs()[intent_id] = job
    if wait:
        _run_external(job, entry, mgr)
        return _public_exec(job)
    core.spawn(_run_external, job, entry, mgr, name="coinfello-wc-execute")
    return _public_exec(job)


def _run_external(job: dict, entry: dict, mgr) -> None:
    cancel: threading.Event = job["cancel"]
    txs = entry["transactions"]
    stop: str | None = None
    try:
        for i, tx in enumerate(txs):
            job.update(index=i + 1, phase="phone")
            try:
                tx_hash = mgr.send_transaction(entry["account"], tx["chain_id"], tx, timeout=PHONE_SECONDS,
                                               cancel=cancel)
            except wc.WalletError as exc:
                stop = exc.kind
                job["error"] = str(exc)
                break
            job["sent"].append({"hash": tx_hash, "purpose": tx["purpose"], "chain_id": tx["chain_id"],
                                "status": "pending", "explorer_url": core.explorer_url(tx_hash)})
            job["phase"] = "receipt"
            outcome = _wait_receipt(tx["chain_id"], tx_hash, cancel, RECEIPT_SECONDS)
            job["sent"][-1]["status"] = {"mined": "confirmed"}.get(outcome, outcome)
            if outcome == "mined":
                continue
            last = i == len(txs) - 1
            if outcome == "unknown" and last:
                break  # sent; just not confirmed yet
            stop = {"reverted": "reverted", "cancelled": "cancelled"}.get(outcome, "unconfirmed")
            break
    finally:
        job["not_sent"] = [tx["purpose"] for tx in txs[len(job["sent"]):]]
        hashes = [row["hash"] for row in job["sent"]]
        job["transaction_hashes"] = hashes
        job["explorer_urls"] = [row["explorer_url"] for row in job["sent"] if row["explorer_url"]]
        if hashes:
            # Recorded even if the server-side intent lapsed while the phone
            # was slow: the server built these transactions, and it decides.
            try:
                core.call("record_external_execution", {"intent_id": entry["intent_id"], "tx_hashes": hashes},
                          timeout=30.0)
                job["recorded"] = True
            except Exception as exc:
                job["record_error"] = str(exc)
        invalidate()
        _finish(job, entry, stop)


def _describe_sent(job: dict) -> str:
    parts = []
    for n, row in enumerate(job["sent"], 1):
        state = {"confirmed": "confirmed", "pending": "sent", "unknown": "sent, not confirmed yet",
                 "reverted": "FAILED on-chain", "cancelled": "sent"}.get(row["status"], row["status"])
        parts.append(f"{n}. {row['purpose']} {short(row['hash'])} ({state})")
    return "; ".join(parts)


def _finish(job: dict, entry: dict, stop: str | None) -> None:
    total, sent, wallet = job["total"], len(job["sent"]), entry["wallet_name"]
    failed_onchain = any(row["status"] == "reverted" for row in job["sent"])
    job["ok"] = stop is None and sent == total and not failed_onchain
    job["status"] = "done" if job["ok"] else ({"cancelled": "cancelled", "rejected": "rejected",
                                               "timeout": "timeout"}.get(stop or "", "failed"))
    job["phase"] = "finished"
    lines: list[str] = []
    if job["ok"]:
        lines.append(f"Done: {sent} of {total} transaction{'s' if total != 1 else ''} sent from {wallet}. {_describe_sent(job)}.")
    else:
        why = {
            "rejected": f"Transaction {sent + 1} of {total} was rejected in {wallet}.",
            "timeout": f"{wallet} did not answer transaction {sent + 1} of {total} within 5 minutes, so Hermes stopped.",
            "cancelled": "Cancelled in Hermes. If your phone still shows a request, reject it there.",
            "disconnected": f"{wallet} disconnected before transaction {sent + 1} of {total}.",
            "reverted": f"Transaction {sent} of {total} failed on-chain, so Hermes stopped.",
            "unconfirmed": f"Transaction {sent} of {total} was not confirmed in time, so Hermes did not send the next one.",
        }.get(stop or "", f"Stopped at transaction {max(sent, 1)} of {total}: {job['error'] or 'see the error'}.")
        lines.append(why)
        lines.append(f"Sent: {_describe_sent(job)}." if sent else "Nothing was sent.")
        if job["not_sent"]:
            lines.append(f"Not sent: {', '.join(job['not_sent'])}.")
        if any(row["purpose"] == "approve" for row in job["sent"]) and job["not_sent"]:
            lines.append("The token approval from the first step stays in place; you can leave it or revoke it later.")
        if sent:
            lines.append("Check the transactions before trying again; prepare a new one to retry.")
    if job["record_error"]:
        lines.append(f"CoinFello did not record it ({job['record_error']}); the transactions themselves are on-chain.")
    job["user_message"] = " ".join(lines)


def exec_status(job_id: str) -> dict:
    job = _exec_jobs().get(str(job_id or ""))
    if job is None:
        raise ValueError("Unknown transaction run.")
    return _public_exec(job)


def cancel_exec(job_id: str) -> dict:
    job = _exec_jobs().get(str(job_id or ""))
    if job is None:
        raise ValueError("Unknown transaction run.")
    job["cancel"].set()
    return _public_exec(job)
