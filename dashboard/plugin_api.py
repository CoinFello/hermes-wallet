"""CoinFello plugin — dashboard backend routes.

Mounted at ``/api/plugins/coinfello/`` by the dashboard plugin system. This
is the HTTP surface the desktop pane talks to (``ctx.rest``); it delegates
everything to ``coinfello_core`` and never raises out to the client (the
plugin contract), folding every failure into ``{"ok": false, "error": ...}``.

Endpoints are plain functions with explicit signatures: FastAPI builds its
request parsing from the signature, so a generic ``*args, **kwargs`` wrapper
would turn those into required query parameters (HTTP 422 on every call).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Dict, Literal, Optional

# Loaded standalone by the dashboard importer (spec_from_file_location), so
# package-relative imports are unavailable: put the plugin directory on the
# path and import the service modules directly.
_PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from fastapi import APIRouter  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import coinfello_accounts as accounts  # noqa: E402
import coinfello_cards as cards  # noqa: E402
import coinfello_core as core  # noqa: E402
import coinfello_earn as earn  # noqa: E402
import coinfello_ledger as ledger  # noqa: E402

router = APIRouter()


def _safe(action: Callable[[], Any]) -> Any:
    """Run ``action``; render any failure as ``{"ok": false, "error": ...,
    "kind": ...}``. ``kind`` lets a caller pick its state without matching
    words: ``signed_out``, ``read_only``, ``card`` (a card refused, e.g.
    expired or unknown) or ``server`` (everything else)."""
    try:
        return action()
    except core.NotSignedIn as exc:
        return {"ok": False, "error": f"Not signed in to CoinFello. {exc}", "kind": "signed_out"}
    except core.NeedsTradingAccess:
        return {
            "ok": False,
            "needs_trading_access": True,
            "error": "This session is read-only. Enable trading to send or swap.",
            "kind": "read_only",
        }
    except cards.CardRefused as exc:  # a ValueError: caught before the next line
        return {"ok": False, "error": str(exc), "kind": "card"}
    except (core.MCPError, ValueError, RuntimeError, accounts.wc.WalletError) as exc:
        return {"ok": False, "error": str(exc), "kind": "server"}
    except Exception as exc:  # plugin contract: never raise out
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "kind": "server"}


class ConnectBody(BaseModel):
    """Accepted for older panes; sign-in is `hermes auth add`, run by the human."""

    email: Optional[str] = None


@router.get("/status")
def status():
    return _safe(core.status)


@router.post("/connect")
def connect(body: ConnectBody):
    return _safe(lambda: core.connect(body.email or ""))


@router.post("/cancel-sign-in")
def cancel_sign_in():
    return _safe(core.cancel_sign_in)


@router.post("/disconnect")
def disconnect():
    return _safe(lambda: core.disconnect(wait=False))


# Reads use the active wallet; ``account`` (an address from /accounts) reads another.


@router.get("/wallet")
def wallet(account: Optional[str] = None):
    return _safe(lambda: core.wallet(account))


@router.get("/portfolio")
def portfolio(account: Optional[str] = None):
    return _safe(lambda: core.portfolio(account))


@router.get("/activity")
def activity(before: Optional[str] = None, account: Optional[str] = None):
    return _safe(lambda: core.activity(before, account))


class SendBody(BaseModel):
    chain_id: int
    token: str
    amount: str
    recipient: str
    account: Optional[str] = None


class IntentBody(BaseModel):
    intent_id: str


@router.post("/send/prepare")
def send_prepare(body: SendBody):
    return _safe(lambda: core.prepare_send(body.chain_id, body.token, body.amount, body.recipient,
                                           account=body.account))


class SwapBody(BaseModel):
    """The pane's own swap form, for wallets CoinFello's swap view cannot
    sign for (phone wallets)."""

    from_chain_id: int
    from_token: str
    to_token: str
    amount: str
    to_chain_id: Optional[int] = None
    slippage: Optional[float] = None
    account: Optional[str] = None


@router.post("/swap/prepare")
def swap_prepare(body: SwapBody):
    def run():
        if not core.supports("prepare_swap"):
            raise RuntimeError("Swapping from a phone wallet needs a CoinFello server update.")
        payload: Dict[str, Any] = {
            "from_chain_id": body.from_chain_id, "from_token": body.from_token.strip(),
            "to_token": body.to_token.strip(), "amount": core.normalize_amount(body.amount),
        }
        if body.to_chain_id:
            payload["to_chain_id"] = body.to_chain_id
        if body.slippage is not None:
            payload["slippage"] = body.slippage
        payload = accounts.with_account("prepare_swap", payload, body.account)
        return core.prepared_intent(core.trading_call("prepare_swap", payload), payload.get("account"))

    return _safe(run)


@router.post("/intent/execute")
def intent_execute(body: IntentBody):
    def run():
        if accounts.external_intent(body.intent_id) is not None:
            # A phone wallet: the phone confirms each transaction; poll the job.
            return {"ok": True, "external": True, "job": accounts.start_external(body.intent_id, wait=False)}
        return core.execute_intent(body.intent_id)

    return _safe(run)


@router.get("/phone/job/{job_id}")
def phone_job(job_id: str):
    return _safe(lambda: accounts.exec_status(job_id))


@router.post("/phone/job/{job_id}/cancel")
def phone_job_cancel(job_id: str):
    return _safe(lambda: accounts.cancel_exec(job_id))


# -- accounts, modes and phone wallets (coinfello_accounts) ---------------------
# Mode changes, disconnecting and removing a wallet exist only here, for the
# pane: no agent tool reaches them.


class AddressBody(BaseModel):
    address: str


class ModeBody(BaseModel):
    account: str
    mode: Literal["manual", "automation"]


@router.get("/accounts")
def accounts_list(refresh: Optional[bool] = None):
    return _safe(lambda: accounts.accounts_model(refresh=bool(refresh)))


@router.post("/accounts/active")
def accounts_active(body: AddressBody):
    return _safe(lambda: accounts.set_active(body.address))


@router.post("/accounts/mode")
def accounts_mode(body: ModeBody):
    return _safe(lambda: accounts.change_mode(body.account, body.mode))


@router.post("/accounts/mode/poll")
def accounts_mode_poll():
    return _safe(accounts.poll_mode_change)


@router.post("/accounts/mode/cancel")
def accounts_mode_cancel():
    return _safe(accounts.cancel_mode_change)


@router.post("/accounts/disconnect")
def accounts_disconnect(body: AddressBody):
    return _safe(lambda: accounts.disconnect_phone(body.address))


@router.post("/accounts/unlink")
def accounts_unlink(body: AddressBody):
    return _safe(lambda: accounts.unlink(body.address))


@router.post("/walletconnect/connect")
def walletconnect_connect():
    return _safe(lambda: accounts.start_connect(surface="desktop"))


@router.get("/walletconnect/connect/{job_id}")
def walletconnect_status(job_id: str):
    return _safe(lambda: accounts.connect_status(job_id))


@router.post("/walletconnect/connect/{job_id}/cancel")
def walletconnect_cancel(job_id: str):
    return _safe(lambda: accounts.cancel_connect(job_id))


# -- Ledger: the human's own hardware wallet over USB, in Manual Mode ----------
#
# Separate from CoinFello's accounts: the address stays in this plugin and
# balances come from each chain's RPC, so CoinFello never learns it. The
# pane's Confirm is the human's approval (as Send's is); the Ledger then asks
# again on its screen.

class LedgerAccountsBody(BaseModel):
    count: Optional[int] = None


class LedgerConnectBody(BaseModel):
    address: Optional[str] = None
    account_index: Optional[int] = None
    nickname: Optional[str] = None


class LedgerAccountBody(BaseModel):
    ledger_account: str


class LedgerSendBody(BaseModel):
    ledger_account: str
    chain: str
    token: str = "ETH"
    amount: str
    to: str


def _ledger(action: Callable[[], Any]) -> Any:
    """``_safe`` for Ledger calls: a device problem reads as its own sentence."""
    def run() -> Any:
        try:
            return action()
        except ledger.LedgerError as exc:
            return {"ok": False, "error": str(exc), "device": True}
    return _safe(run)


@router.get("/ledger")
def ledger_overview(device: bool = False):
    """The connected Ledger accounts; the USB device is opened only with
    ``?device=true``, so the pane's polling never collides with a signing step."""
    def overview() -> dict:
        result: dict[str, Any] = {"ok": True, "accounts": ledger.saved_accounts()}
        if device:
            probe = ledger.status({})
            result["device"] = {key: probe.get(key) for key in ("device", "app", "ready", "detail")}
        return result

    return _ledger(overview)


@router.post("/ledger/accounts")
def ledger_accounts(body: LedgerAccountsBody):
    return _ledger(lambda: {"ok": True, **ledger.accounts(body.model_dump(exclude_none=True))})


@router.post("/ledger/connect")
def ledger_connect(body: LedgerConnectBody):
    return _ledger(lambda: ledger.connect(body.model_dump(exclude_none=True)))


@router.post("/ledger/forget")
def ledger_forget(body: LedgerAccountBody):
    return _ledger(lambda: ledger.forget({"ledger_account": body.ledger_account}))


@router.get("/ledger/wallet")
def ledger_wallet(ledger_account: str):
    """A Ledger account's address and balances, read from each chain's RPC."""
    def wallet() -> dict:
        saved = ledger.account_for(ledger_account)
        holdings, _used, unreadable = ledger._holdings(saved["address"])
        return {
            "ok": True,
            "address": saved["address"],
            "label": ledger.account_label(saved),
            "holdings": holdings,
            "unreadable": unreadable,
            "qr_svg": core.qr_svg_data_uri(saved["address"]),
        }

    return _ledger(wallet)


@router.post("/ledger/send/prepare")
def ledger_send_prepare(body: LedgerSendBody):
    return _ledger(lambda: ledger.prepare_send({
        "chain": body.chain,
        "to": body.to,
        "amount": body.amount,
        "token": body.token,
        "from_account": body.ledger_account,
    }))


@router.post("/ledger/send")
def ledger_send(body: IntentBody):
    return _ledger(lambda: ledger.send({"intent_id": body.intent_id}))


class EmbedTokenBody(BaseModel):
    """Which embedded view the token is for; the pane's swap view sends none."""

    scope: Literal["swap", "earn", "portfolio", "strategies"] = "swap"


EARN_READ_ONLY = (
    "This session is read-only, so Earn cannot open for deposits. "
    "Close this and set a daily limit to deposit."
)


@router.post("/embed-token")
def embed_token(body: Optional[EmbedTokenBody] = None):
    scope = body.scope if body else "swap"
    if scope != "earn":
        return _safe(lambda: core.embed_token(scope))

    def mint_earn():
        try:
            return core.embed_token("earn")
        except core.NeedsTradingAccess:
            # The server refused a read-only session. Say it in the pane's
            # words (the server's are written for the agent).
            return {"ok": False, "needs_trading_access": True, "error": EARN_READ_ONLY}

    return _safe(mint_earn)


# -- the Earn view: "open Earn" requests the model leaves (coinfello_earn) -------


@router.get("/earn/request")
def earn_request():
    return _safe(lambda: {"ok": True, "request": earn.pending_request()})


@router.post("/earn/request/{request_id}/consume")
def earn_request_consume(request_id: str):
    return _safe(lambda: earn.consume_request(request_id))


class LimitBody(BaseModel):
    """``limit_usd`` None means read only."""

    limit_usd: Optional[float] = None


@router.post("/limit")
def limit(body: LimitBody):
    return _safe(lambda: core.change_daily_limit(body.limit_usd))


@router.post("/limit/poll")
def limit_poll():
    return _safe(core.poll_limit_change)


@router.post("/limit/cancel")
def limit_cancel():
    return _safe(core.cancel_limit_change)


@router.post("/forget-account")
def forget_account():
    """'Use a different account' on the sign-in screen."""

    def run():
        core.forget_account_hint()
        return {"ok": True}

    return _safe(run)


# -- MCP App cards (coinfello_show_card) -----------------------------------------
# The pane mounts each card in a sandboxed frame and relays its bridge here.
# coinfello_cards decides what a card may call; /call never runs a tool that
# moves funds, it returns the confirmation, and only /execute (the pane's
# Confirm button) runs it.


class CardCallBody(BaseModel):
    tool: str
    arguments: Optional[Dict[str, Any]] = None


class CardExecuteBody(BaseModel):
    confirm_id: str


@router.get("/cards")
def cards_list():
    return _safe(lambda: {"ok": True, "cards": cards.list_cards()})


@router.get("/cards/{card_id}")
def card_document(card_id: str, theme: Optional[str] = None):
    return _safe(lambda: cards.card_document(card_id, theme or ""))


@router.post("/cards/{card_id}/call")
def card_call(card_id: str, body: CardCallBody):
    return _safe(lambda: cards.card_call(card_id, body.tool, body.arguments or {}))


@router.post("/cards/{card_id}/execute")
def card_execute(card_id: str, body: CardExecuteBody):
    return _safe(lambda: cards.card_execute(card_id, body.confirm_id))


@router.post("/cards/{card_id}/dismiss")
def card_dismiss(card_id: str):
    return _safe(lambda: cards.dismiss_card(card_id))


# -- the desktop half reports itself loaded ---------------------------------------
# A card is drawn (in the chat or the pane) only while it is; otherwise the
# agent gets the card's text. The body is the load's own id; the backend
# stamps the time, and nothing else is read from it.


class DesktopBody(BaseModel):
    instance: str


@router.post("/desktop/loaded")
def desktop_loaded(body: DesktopBody):
    return _safe(lambda: cards.note_desktop_loaded(body.instance))


@router.post("/desktop/unloaded")
def desktop_unloaded(body: DesktopBody):
    return _safe(lambda: cards.note_desktop_unloaded(body.instance))
