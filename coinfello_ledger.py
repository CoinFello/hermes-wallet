"""Ledger signer: sends from the human's own Ledger address (coinfello-pm#1320).

Manual Mode only, and separate from CoinFello's accounts: the plugin builds
a plain send (native, or an allowlisted ERC-20), Hermes asks the human to
approve the plugin's summary of it, then the Ledger shows the same send on its
screen and the human confirms it there. The plugin broadcasts the signed
transaction to the chain's RPC itself. The Ledger address lives only in this
plugin's local state; CoinFello never learns it, and balances are read from
each chain's RPC.

Two halves:
  - the device: USB HID framing and the Ethereum app's APDUs (address, token
    descriptor, sign), with each status word turned into one plain sentence;
  - the flow the tools call: connect, status, prepare_send, send, with
    single-use prepared sends kept here (never in coinfello_trades' cache, so
    ``coinfello_execute`` can never run a Ledger send, nor the reverse).
"""

from __future__ import annotations

import json
import re
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

try:  # package import inside Hermes; plain import in tests
    from . import coinfello_evm as evm
    from . import coinfello_state as state
except ImportError:  # pragma: no cover
    import coinfello_evm as evm  # type: ignore[no-redef]
    import coinfello_state as state  # type: ignore[no-redef]


class LedgerError(RuntimeError):
    """A device problem, worded for the human; ``status`` is the device's
    status word when it sent one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Rejected(LedgerError):
    """The human declined on the device."""


# -- USB HID transport --------------------------------------------------------

LEDGER_VENDOR_ID = 0x2C97
#: The HID interface that carries APDUs (the others are FIDO / keyboard).
_APDU_USAGE_PAGE = 0xFFA0
_CHANNEL = 0x0101
_TAG_APDU = 0x05
_PACKET_SIZE = 64
#: Answers that need no human (address without display, app name).
_QUICK_TIMEOUT_MS = 10_000
#: Answers that wait for the human to read the screen and press a button.
_HUMAN_TIMEOUT_MS = 180_000

SW_OK = 0x9000
STATUS_MESSAGES = {
    0x6985: "Rejected on the Ledger. Nothing was signed or sent.",
    0x5515: "The Ledger is locked. Unlock it with your PIN and try again.",
    0x6B0C: "The Ledger is locked. Unlock it with your PIN and try again.",
    0x6511: "Open the Ethereum app on the Ledger and try again.",
    0x6E00: "Open the Ethereum app on the Ledger and try again.",
    0x6E01: "Open the Ethereum app on the Ledger and try again.",
    0x6D00: "Open the Ethereum app on the Ledger and try again.",
    0x6D02: "Open the Ethereum app on the Ledger and try again.",
    0x6A80: (
        "The Ledger's Ethereum app refused the transaction data. Update the "
        "Ethereum app in Ledger Live and try again."
    ),
    0x6A84: "The Ledger ran out of memory for this transaction. Try again.",
}


class HidDevice(Protocol):
    def write(self, data: bytes) -> int: ...
    def read(self, size: int, timeout_ms: int = 0) -> list[int]: ...
    def close(self) -> None: ...


def open_device() -> HidDevice:
    """The first Ledger on USB, opened on its APDU interface."""
    try:
        import hid
    except ImportError as exc:
        raise LedgerError(
            "USB support is missing (the hidapi package). Run "
            "`hermes plugins enable coinfello` again to install it."
        ) from exc
    candidates = hid.enumerate(LEDGER_VENDOR_ID)
    chosen = next(
        (d for d in candidates if d.get("usage_page") == _APDU_USAGE_PAGE),
        next((d for d in candidates if d.get("interface_number") == 0), None),
    )
    if chosen is None:
        raise LedgerError("No Ledger found. Plug it in over USB, unlock it and open the Ethereum app.")
    device = hid.device()
    try:
        device.open_path(chosen["path"])
    except OSError as exc:
        raise LedgerError(
            "Could not open the Ledger. Close Ledger Live (it holds the device) and try again."
        ) from exc
    return device


def _frames(apdu: bytes) -> list[bytes]:
    """The 64-byte HID packets carrying one APDU (each prefixed by report id 0)."""
    data = struct.pack(">H", len(apdu)) + apdu
    room = _PACKET_SIZE - 5
    packets = []
    for seq, start in enumerate(range(0, len(data), room)):
        header = struct.pack(">HBH", _CHANNEL, _TAG_APDU, seq)
        packets.append(b"\x00" + (header + data[start:start + room]).ljust(_PACKET_SIZE, b"\x00"))
    return packets


class Transport:
    def __init__(self, device: HidDevice):
        self.device = device

    def close(self) -> None:
        try:
            self.device.close()
        except Exception:
            pass

    def _read_packet(self, seq: int, timeout_ms: int) -> bytes:
        packet = bytes(self.device.read(_PACKET_SIZE, timeout_ms))
        if not packet:
            raise LedgerError("The Ledger did not answer in time. Nothing was sent.")
        if struct.unpack(">HBH", packet[:5]) != (_CHANNEL, _TAG_APDU, seq):
            raise LedgerError("The Ledger sent an unexpected answer. Unplug it, plug it back in and try again.")
        return packet[5:]

    def exchange(self, apdu: bytes, timeout_ms: int = _QUICK_TIMEOUT_MS) -> bytes:
        """Send one APDU; the answer's data, or a LedgerError for its status word."""
        try:
            for packet in _frames(apdu):
                self.device.write(packet)
            body = self._read_packet(0, timeout_ms)
            total = struct.unpack(">H", body[:2])[0]
            answer = body[2:]
            seq = 1
            while len(answer) < total:
                answer += self._read_packet(seq, timeout_ms)
                seq += 1
        except OSError as exc:
            raise LedgerError("Lost the Ledger mid-request. Plug it back in and try again.") from exc
        answer = answer[:total]
        if len(answer) < 2:
            raise LedgerError("The Ledger sent an empty answer. Try again.")
        status = int.from_bytes(answer[-2:], "big")
        if status != SW_OK:
            message = STATUS_MESSAGES.get(status, f"The Ledger refused (status 0x{status:04X}). Nothing was sent.")
            raise (Rejected if status == 0x6985 else LedgerError)(message, status)
        return answer[:-2]


# -- the Ethereum app ---------------------------------------------------------

_CLA = 0xE0
_INS_GET_ADDRESS = 0x02
_INS_SIGN_TX = 0x04
_INS_PROVIDE_ERC20 = 0x0A
_HARDENED = 0x8000_0000
_MAX_CHUNK = 255


def derivation_path(index: int) -> list[int]:
    """``m/44'/60'/{index}'/0/0``: Ledger Live's Ethereum account ``index``
    (its "Ethereum 2" is index 1). MetaMask's ``m/44'/60'/0'/0/{index}`` agrees
    only on index 0."""
    if not 0 <= index < 2**31:
        raise ValueError("account_index must be 0 or more.")
    return [44 | _HARDENED, 60 | _HARDENED, index | _HARDENED, 0, 0]


def path_text(index: int) -> str:
    return f"m/44'/60'/{index}'/0/0"


def _encode_path(path: list[int]) -> bytes:
    return bytes([len(path)]) + b"".join(struct.pack(">I", p) for p in path)


def _apdu(cla: int, ins: int, p1: int, p2: int, data: bytes = b"") -> bytes:
    return bytes([cla, ins, p1, p2, len(data)]) + data


def app_name(transport: Transport) -> str:
    """The app open on the device (``"Ethereum"``; ``"BOLOS"`` on the dashboard)."""
    answer = transport.exchange(_apdu(0xB0, 0x01, 0x00, 0x00))
    if len(answer) < 2 or answer[0] != 0x01:
        return ""
    return answer[2:2 + answer[1]].decode("ascii", "replace")


def require_ethereum_app(transport: Transport) -> None:
    name = app_name(transport)
    if name != "Ethereum":
        raise LedgerError(
            "Open the Ethereum app on the Ledger and try again"
            + (f" (it shows {name})." if name and name != "BOLOS" else ".")
        )


def get_address(transport: Transport, path: list[int], display: bool) -> str:
    """The address at ``path``; with ``display`` the human compares it on the
    device and confirms (a decline raises Rejected)."""
    answer = transport.exchange(
        _apdu(_CLA, _INS_GET_ADDRESS, 0x01 if display else 0x00, 0x00, _encode_path(path)),
        _HUMAN_TIMEOUT_MS if display else _QUICK_TIMEOUT_MS,
    )
    key_length = answer[0]
    offset = 1 + key_length
    address_length = answer[offset]
    text = answer[offset + 1:offset + 1 + address_length].decode("ascii")
    return evm.parse_address("0x" + text.removeprefix("0x"))


def provide_token(transport: Transport, descriptor: bytes) -> None:
    """Tell the app which token the next transfer moves, so it shows its ticker."""
    transport.exchange(_apdu(_CLA, _INS_PROVIDE_ERC20, 0x00, 0x00, descriptor))


def sign_transaction(transport: Transport, path: list[int], unsigned: bytes) -> tuple[int, int, int]:
    """(y_parity, r, s) for an EIP-1559 transaction the human confirmed on the device."""
    payload = _encode_path(path) + unsigned
    chunks = [payload[i:i + _MAX_CHUNK] for i in range(0, len(payload), _MAX_CHUNK)]
    answer = b""
    for number, chunk in enumerate(chunks):
        last = number == len(chunks) - 1
        answer = transport.exchange(
            _apdu(_CLA, _INS_SIGN_TX, 0x00 if number == 0 else 0x80, 0x00, chunk),
            _HUMAN_TIMEOUT_MS if last else _QUICK_TIMEOUT_MS,
        )
    if len(answer) < 65:
        raise LedgerError("The Ledger sent an incomplete signature. Nothing was sent.")
    v = answer[0]
    # Typed transactions come back as the parity itself; some app versions add 27.
    if v in (0, 1):
        y_parity = v
    elif v in (27, 28):
        y_parity = v - 27
    else:
        raise LedgerError("The Ledger sent an unexpected signature. Nothing was sent.")
    return y_parity, int.from_bytes(answer[1:33], "big"), int.from_bytes(answer[33:65], "big")


# -- the token allowlist ------------------------------------------------------

@dataclass(frozen=True)
class Token:
    chain_id: int
    address: str
    ticker: str
    decimals: int
    descriptor: bytes


TOKENS_FILE = Path(__file__).resolve().parent / "ledger_tokens.json"


def allowlisted_tokens() -> list[Token]:
    rows = json.loads(TOKENS_FILE.read_text())["tokens"]
    return [
        Token(
            chain_id=int(row["chain_id"]),
            address=evm.parse_address(row["address"]),
            ticker=str(row["ticker"]),
            decimals=int(row["decimals"]),
            descriptor=bytes.fromhex(row["descriptor"]),
        )
        for row in rows
    ]


def token_for(chain: evm.Chain, value: Any) -> Token | None:
    """None for the chain's native coin; the allowlisted token; else a refusal."""
    text = str(value if value is not None else "").strip()
    if not text or text.lower() in ("native", chain.native_symbol.lower()):
        return None
    listed = [t for t in allowlisted_tokens() if t.chain_id == chain.chain_id]
    for token in listed:
        if text.lower() in (token.ticker.lower(), token.address):
            return token
    names = ", ".join([chain.native_symbol] + [t.ticker for t in listed])
    raise ValueError(
        f"A Ledger send on {chain.name} can move {names}. Other tokens are "
        "refused so the Ledger never signs data it cannot show you."
    )


# -- local account ------------------------------------------------------------

def saved_accounts() -> list[dict]:
    """Every Ledger account the human confirmed on the device, by account number."""
    saved = state.load_state()
    accounts = [a for a in saved.get("ledger_accounts") or [] if isinstance(a, dict) and a.get("address")]
    # Before several accounts were kept, one lived under "ledger". Only account 0
    # carries over: its path is the same under Ledger Live's numbering.
    legacy = saved.get("ledger")
    if (
        isinstance(legacy, dict)
        and legacy.get("address")
        and int(legacy.get("account_index") or 0) == 0
        and not any(int(a.get("account_index") or 0) == 0 for a in accounts)
    ):
        accounts.append({"address": legacy["address"], "account_index": 0, "path": path_text(0)})
    return sorted(accounts, key=lambda a: int(a.get("account_index") or 0))


def forget(args: dict) -> dict:
    """Remove a connected Ledger account from this plugin. Nothing on the
    device or on-chain changes; connecting it again brings it back."""
    account = account_for(args.get("ledger_account"))
    others = [a for a in saved_accounts() if a["address"] != account["address"]]
    state.save_state({"ledger_accounts": others, "ledger": None})
    return {"ok": True, "removed": account["address"]}


def ledger_live_name(index: int) -> str:
    """Ledger Live's default name: ``Ethereum``, then ``Ethereum 2`` for index 1.
    A name changed in Ledger Live stays in that app; the device cannot tell it."""
    return "Ethereum" if index == 0 else f"Ethereum {index + 1}"


def account_label(account: dict) -> str:
    """``Savings (0xb0ce…)`` when named, else ``Ethereum 2 (0xb0ce…)``, as the pane names it."""
    name = account.get("nickname") or ledger_live_name(int(account["account_index"]))
    return f"{name} ({account['address']})"


def account_for(value: Any) -> dict:
    """The connected account named by nickname, Ledger Live name or address;
    the only one when unnamed. Not by bare number: "2" could mean index 2 or
    "Ethereum 2", which is index 1."""
    accounts = saved_accounts()
    if not accounts:
        raise ValueError("No Ledger connected yet. Call coinfello_ledger_connect first.")
    listed = ", ".join(account_label(a) for a in accounts)
    text = str(value if value is not None else "").strip().lower()
    if not text:
        if len(accounts) == 1:
            return accounts[0]
        raise ValueError(f"Several Ledger accounts are connected: {listed}. Ask the human which one to send from.")
    for account in accounts:
        names = (ledger_live_name(int(account["account_index"])), str(account.get("nickname") or ""))
        if text == account["address"] or text in (name.lower() for name in names):
            return account
    raise ValueError(
        f"That Ledger account is not connected. Connected: {listed}. To use another, "
        "call coinfello_ledger_accounts so the human can pick it, then coinfello_ledger_connect."
    )


NICKNAME_MAX = 32
#: Letters, digits, spaces and ``-_.``: the nickname is printed in Hermes'
#: approval prompt, so it cannot carry punctuation that reads as part of it.
_NICKNAME_RE = re.compile(r"[A-Za-z0-9 _.-]+")


def clean_nickname(value: Any, index: int) -> str:
    """A nickname the human can say later: short, plain characters, unique,
    and not mistakable for an account number or an address."""
    name = " ".join(str(value if value is not None else "").split())
    if not name:
        return ""
    if len(name) > NICKNAME_MAX:
        raise ValueError(f"Keep the nickname to {NICKNAME_MAX} characters.")
    if not _NICKNAME_RE.fullmatch(name):
        raise ValueError("Use only letters, digits, spaces and - _ . in a nickname.")
    if name.isdigit() or name.lower().startswith("0x"):
        raise ValueError("Pick a nickname that is not a number or an address, like \"Savings\".")
    if re.fullmatch(r"ethereum( \d+)?", name.lower()) and name.lower() != ledger_live_name(index).lower():
        raise ValueError(f"\"{name}\" is Ledger Live's name for another account. Pick another nickname.")
    for account in saved_accounts():
        if int(account["account_index"]) != index and str(account.get("nickname") or "").lower() == name.lower():
            raise ValueError(f"\"{name}\" already names {account_label(account)}. Pick another nickname.")
    return name


#: Every USB call runs on this one long-lived thread. hidapi on macOS ties its
#: device manager to a thread's run loop, and calling it from Hermes's
#: changing request threads killed the process (SIGTRAP in hid_enumerate).
#: One worker also means one device session at a time.
_usb_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="coinfello-ledger-usb")


def _on_usb_thread(work):
    return _usb_thread.submit(work).result()


def _with_device(work):
    def session():
        transport = Transport(_open())
        try:
            require_ethereum_app(transport)
            return work(transport)
        finally:
            transport.close()

    return _on_usb_thread(session)


#: Swapped out by tests for a fake device.
_open = open_device


#: How many Ledger Live accounts connect-by-address searches.
ADDRESS_SEARCH_ACCOUNTS = 20


def _find_account(transport: Transport, wanted: str) -> int:
    """The account number of ``wanted`` on this Ledger, read without asking the human."""
    for index in range(ADDRESS_SEARCH_ACCOUNTS):
        if get_address(transport, derivation_path(index), display=False) == wanted:
            return index
    raise LedgerError(
        f"{wanted} is not among the first {ADDRESS_SEARCH_ACCOUNTS} Ethereum accounts on "
        "this Ledger. Check it is an account of this Ledger (Ledger Live shows each "
        "account's address)."
    )


def connect(args: dict) -> dict:
    wanted = evm.parse_address(args["address"]) if str(args.get("address") or "").strip() else None
    if not wanted:
        clean_nickname(args.get("nickname"), int(args.get("account_index") or 0))  # refuse before the device asks

    def confirm(transport: Transport) -> tuple[int, str]:
        index = _find_account(transport, wanted) if wanted else int(args.get("account_index") or 0)
        return index, get_address(transport, derivation_path(index), display=True)

    index, address = _with_device(confirm)
    nickname = clean_nickname(args.get("nickname"), index)
    previous = next((a for a in saved_accounts() if int(a["account_index"]) == index), {})
    others = [a for a in saved_accounts() if int(a["account_index"]) != index]
    account = {"address": address, "account_index": index, "path": path_text(index)}
    if nickname or previous.get("nickname"):
        account["nickname"] = nickname or previous["nickname"]
    state.save_state({"ledger_accounts": sorted(others + [account], key=lambda a: a["account_index"])})
    return {
        "ok": True,
        "address": address,
        "account_index": index,
        "ledger_live_name": ledger_live_name(index),
        "nickname": account.get("nickname"),
        "path": path_text(index),
        "next": (
            "The human confirmed this address on the Ledger. It is saved in "
            "this plugin only (CoinFello does not know it), next to any Ledger "
            "accounts connected before. If it has no nickname, offer to name it "
            "(connect again with nickname) so the human can say \"send from "
            "Savings\" later. Sends go through coinfello_ledger_prepare_send "
            "(from_account picks the account), then coinfello_ledger_send."
        ),
    }


ACCOUNTS_DEFAULT = 5


#: Balance reads in flight at once. Public RPCs answer slowly, so reading
#: accounts and chains one after another kept Add wallet > Ledger waiting.
_RPC_WORKERS = 12


def _chain_holdings(chain: evm.Chain, address: str, tokens: list) -> tuple[list[dict], bool] | None:
    """(non-zero balances, ever used) on one chain; None if its RPC could not be read."""
    rpc = evm.Rpc(chain)
    holdings: list[dict] = []
    try:
        native = rpc.native_balance(address)
        used = native > 0 or rpc.nonce(address) > 0
        if native:
            holdings.append({"chain": chain.name, "symbol": chain.native_symbol,
                             "amount": evm.from_base_units(native, evm.NATIVE_DECIMALS), "testnet": chain.testnet})
        for token in (t for t in tokens if t.chain_id == chain.chain_id):
            amount = rpc.token_balance(token.address, address)
            if amount:
                used = True
                holdings.append({"chain": chain.name, "symbol": token.ticker,
                                 "amount": evm.from_base_units(amount, token.decimals), "testnet": chain.testnet})
    except evm.RpcError:
        return None
    return holdings, used


def _holdings_of(addresses: list[str]) -> list[tuple[list[dict], bool, list[str]]]:
    """``_holdings`` for each address, reading every account's chains at once."""
    tokens = allowlisted_tokens()
    chains = list(evm.CHAINS.values())
    pairs = [(address, chain) for address in addresses for chain in chains]
    with ThreadPoolExecutor(max_workers=min(_RPC_WORKERS, len(pairs)), thread_name_prefix="coinfello-ledger-rpc") as pool:
        read = list(pool.map(lambda pair: _chain_holdings(pair[1], pair[0], tokens), pairs))
    results = []
    for i in range(len(addresses)):
        holdings: list[dict] = []
        used = False
        unreadable: list[str] = []
        for chain, got in zip(chains, read[i * len(chains):(i + 1) * len(chains)]):
            if got is None:
                unreadable.append(chain.name)
            else:
                holdings += got[0]
                used = used or got[1]
        results.append((holdings, used, unreadable))
    return results


def _holdings(address: str) -> tuple[list[dict], bool, list[str]]:
    """(non-zero balances, ever used, chains that could not be read) on every supported chain."""
    return _holdings_of([address])[0]


def accounts(args: dict) -> dict:
    """The Ledger's first accounts with what each holds, so the human can tell
    them apart and pick one. Reads addresses without asking on the device."""
    count = max(1, min(int(args.get("count") or ACCOUNTS_DEFAULT), ADDRESS_SEARCH_ACCOUNTS))
    addresses = _with_device(
        lambda transport: [get_address(transport, derivation_path(i), display=False) for i in range(count)]
    )
    saved = {a["address"]: a for a in saved_accounts()}
    listed = []
    for index, (address, (holdings, used, unreadable)) in enumerate(zip(addresses, _holdings_of(addresses))):
        entry: dict[str, Any] = {
            "account_index": index,
            "ledger_live_name": ledger_live_name(index),
            "address": address,
            "holdings": holdings,
            "unused": not used and not unreadable,
            "connected": address in saved,
        }
        if saved.get(address, {}).get("nickname"):
            entry["nickname"] = saved[address]["nickname"]
        if unreadable:
            entry["unreadable_chains"] = unreadable
        listed.append(entry)
    return {
        "accounts": listed,
        "next": (
            "Show the human each account: its nickname or Ledger Live name, the "
            "address shortened (0x1234…abcd) and its holdings, marking unused "
            "ones. Ask which one they mean. Then call coinfello_ledger_connect "
            "with that address (and a nickname if they want one): the Ledger "
            "shows it for them to confirm. Nothing is saved until then."
        ),
    }


def status(_args: dict) -> dict:
    result: dict[str, Any] = {"connected_accounts": [
        {**a, "ledger_live_name": ledger_live_name(int(a["account_index"]))} for a in saved_accounts()
    ]}

    def probe() -> dict:
        try:
            transport = Transport(_open())
        except LedgerError as exc:
            return {"device": "not found", "detail": str(exc)}
        try:
            name = app_name(transport)
        except LedgerError as exc:
            return {"device": "found", "detail": str(exc)}
        finally:
            transport.close()
        return {"device": "found", "app": name or "unknown", "ready": name == "Ethereum"}

    return {**result, **_on_usb_thread(probe)}


# -- prepared sends -----------------------------------------------------------

INTENT_TTL_SECONDS = 120
#: Headroom on the node's gas estimate for a token transfer; a native send is exactly 21000.
_TOKEN_GAS_HEADROOM = 1.2

_intents: dict[str, dict] = {}
_intents_lock = threading.Lock()


def describe(intent: dict) -> str:
    return (
        f"Send {intent['amount']} {intent['symbol']} on {intent['chain_name']} from your "
        f"Ledger, {intent.get('from_label') or intent['from']}, to {intent['to']}. Network fee at most "
        f"{intent['max_fee']} {intent['native_symbol']}. Irreversible. You confirm "
        "it again on the Ledger's screen."
    )


def recall(intent_id: str) -> dict | None:
    """The summary of a live prepared send, or None (unknown, used or expired)."""
    with _intents_lock:
        entry = _intents.get(str(intent_id or "").strip())
    if not entry or entry["expires"] < time.monotonic():
        return None
    return entry["summary"]


def _take(intent_id: str) -> dict | None:
    with _intents_lock:
        entry = _intents.pop(str(intent_id or "").strip(), None)
    if not entry or entry["expires"] < time.monotonic():
        return None
    return entry


def prepare_send(args: dict) -> dict:
    account = account_for(args.get("from_account"))
    chain = evm.chain_for(args.get("chain"))
    token = token_for(chain, args.get("token"))
    recipient = evm.parse_address(args.get("to"))
    sender = account["address"]
    decimals = token.decimals if token else evm.NATIVE_DECIMALS
    amount = evm.to_base_units(args.get("amount"), decimals)

    rpc = evm.Rpc(chain)
    if token:
        target, value, data = token.address, 0, evm.erc20_transfer_data(recipient, amount)
    else:
        target, value, data = recipient, amount, b""
    gas = rpc.estimate_gas(sender, target, value, data)
    if token:
        gas = int(gas * _TOKEN_GAS_HEADROOM)
    priority, max_fee = rpc.fees()
    tx = evm.Eip1559Tx(
        chain_id=chain.chain_id,
        nonce=rpc.nonce(sender),
        max_priority_fee_per_gas=priority,
        max_fee_per_gas=max_fee,
        gas=gas,
        to=target,
        value=value,
        data=data,
    )

    native_balance = rpc.native_balance(sender)
    if token and rpc.token_balance(token.address, sender) < amount:
        raise ValueError(f"The Ledger address does not hold {args.get('amount')} {token.ticker} on {chain.name}.")
    if native_balance < value + tx.max_cost_wei:
        raise ValueError(
            f"The Ledger address needs more {chain.native_symbol} on {chain.name} "
            "to cover this send and its network fee."
        )

    summary = {
        "chain_name": chain.name,
        "chain_id": chain.chain_id,
        "from": sender,
        "from_label": account_label(account),
        "to": recipient,
        "amount": evm.from_base_units(amount, decimals),
        "symbol": token.ticker if token else chain.native_symbol,
        "native_symbol": chain.native_symbol,
        "max_fee": evm.from_base_units(tx.max_cost_wei, evm.NATIVE_DECIMALS),
        "testnet": chain.testnet,
    }
    intent_id = f"ledger-{uuid.uuid4()}"
    with _intents_lock:
        now = time.monotonic()
        for key in [k for k, v in _intents.items() if v["expires"] < now]:
            del _intents[key]
        _intents[intent_id] = {
            "summary": summary,
            "tx": tx,
            "token": token,
            "account_index": int(account.get("account_index") or 0),
            "expires": now + INTENT_TTL_SECONDS,
        }
    return {
        "ok": True,
        "intent_id": intent_id,
        "expires_in_seconds": INTENT_TTL_SECONDS,
        "summary": summary,
        "description": describe(summary),
        "next": (
            "NOTHING has been sent. Show the human the description. Only if "
            "they agree, call coinfello_ledger_send with this intent_id: Hermes "
            "asks them to approve, then the Ledger asks them to confirm."
        ),
    }


def send(args: dict) -> dict:
    """Sign a prepared send on the Ledger and broadcast it (the hook already
    had the human approve it in Hermes)."""
    entry = _take(args.get("intent_id"))
    if entry is None:
        raise ValueError("Unknown, used or expired Ledger send: prepare it again.")
    summary, tx, token = entry["summary"], entry["tx"], entry["token"]
    path = derivation_path(entry["account_index"])

    def sign(transport: Transport) -> tuple[int, int, int]:
        if get_address(transport, path, display=False) != summary["from"]:
            raise LedgerError(
                "This Ledger is not the one connected earlier. Plug in that "
                "Ledger, or call coinfello_ledger_connect to use this one."
            )
        if token:
            provide_token(transport, token.descriptor)
        return sign_transaction(transport, path, tx.unsigned())

    y_parity, r, s = _with_device(sign)
    chain = evm.CHAINS[summary["chain_id"]]
    raw = tx.signed(y_parity, r, s)
    # Hashed before broadcasting: a broadcast that errors (a timeout, a dropped
    # connection) may still have reached the node, and the intent is spent.
    tx_hash = evm.transaction_hash(raw)
    try:
        evm.Rpc(chain).send_raw(raw)
    except evm.RpcError as exc:
        return {
            "ok": False,
            "outcome_unknown": True,
            "error": f"The broadcast may not have gone through: {exc}",
            "transaction_hash": tx_hash,
            "explorer_link": evm.explorer_tx_url(chain, tx_hash),
            "summary": describe(summary),
            "next": (
                "OUTCOME UNKNOWN: the Ledger signed and the transaction may "
                "already be on its way. Do NOT prepare or send it again. Give "
                "the human the explorer link and ask them to check it first; "
                "only if it shows no transaction after a few minutes is it "
                "safe to send again."
            ),
        }
    return {
        "ok": True,
        "transaction_hash": tx_hash,
        "explorer_link": evm.explorer_tx_url(chain, tx_hash),
        "summary": describe(summary),
        "next": "Sent. Give the human the explorer link; it confirms in a block or two.",
    }
