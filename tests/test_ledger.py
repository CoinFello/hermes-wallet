"""Ledger sends (coinfello-pm#1320): device transport, flow and approval gate.

The contract under test:
  - APDUs travel in Ledger's 64-byte HID framing, in order, however long;
  - each device status word reads as one plain sentence; a decline is Rejected;
  - connect has the human confirm the address on the device and saves it locally;
  - prepare builds the send the human sees, refuses tokens the device cannot
    show by name and sends the plugin cannot pay for;
  - send runs once, only on the Ledger that was connected, gives the device the
    token descriptor before an ERC-20 transfer, and broadcasts exactly the
    bytes the device signed;
  - the Hermes gate approves only a live prepared Ledger send (one rule key per
    intent), never mixes it with coinfello_execute, and fails closed.
"""

from __future__ import annotations

import importlib.util
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

import coinfello_evm as evm
import coinfello_ledger as ledger
import coinfello_trades as trades
from test_ledger_evm import ERC20, NATIVE

LEDGER_ADDRESS = "0x" + "ab" * 20
RECIPIENT = NATIVE["tx"].to


# -- a fake Ledger on the other end of the HID framing -----------------------

class FakeLedger:
    def __init__(self, address=LEDGER_ADDRESS, app="Ethereum", signature=(NATIVE["v"], NATIVE["r"], NATIVE["s"])):
        self.address = address
        #: Ledger Live account number -> address, for accounts other than 0.
        self.accounts: dict[int, str] = {}
        self.app = app
        self.signature = signature
        self.sign_status = 0x9000
        self.address_status = 0x9000
        self.apdus: list[bytes] = []
        self.signed_payload = b""
        self.closed = False
        self._incoming = b""
        self._expected: int | None = None
        self._next_seq = 0
        self._out: list[bytes] = []

    # HidDevice
    def write(self, data: bytes) -> int:
        assert data[0] == 0 and len(data) == 65
        packet = data[1:]
        channel, tag, seq = struct.unpack(">HBH", packet[:5])
        assert (channel, tag, seq) == (0x0101, 0x05, self._next_seq)
        body = packet[5:]
        if seq == 0:
            self._expected = struct.unpack(">H", body[:2])[0]
            body = body[2:]
        self._incoming += body
        self._next_seq += 1
        if len(self._incoming) >= self._expected:
            apdu = self._incoming[: self._expected]
            self._incoming, self._expected, self._next_seq = b"", None, 0
            self.apdus.append(apdu)
            self._queue(self.answer(apdu))
        return len(data)

    def read(self, size: int, timeout_ms: int = 0) -> list[int]:
        return list(self._out.pop(0)) if self._out else []

    def close(self) -> None:
        self.closed = True

    def _queue(self, answer: bytes) -> None:
        data = struct.pack(">H", len(answer)) + answer
        for seq, start in enumerate(range(0, len(data), 59)):
            self._out.append((struct.pack(">HBH", 0x0101, 0x05, seq) + data[start:start + 59]).ljust(64, b"\x00"))

    # the Ethereum app
    def answer(self, apdu: bytes) -> bytes:
        cla, ins, p1 = apdu[0], apdu[1], apdu[2]
        data = apdu[5:]
        if (cla, ins) == (0xB0, 0x01):
            name = self.app.encode()
            return bytes([1, len(name)]) + name + bytes([5]) + b"1.0.0" + b"\x90\x00"
        if self.app != "Ethereum":
            return b"\x6e\x00"
        if ins == 0x02:
            if self.address_status != 0x9000:
                return self.address_status.to_bytes(2, "big")
            account = int.from_bytes(data[1 + 8:1 + 12], "big") & 0x7FFF_FFFF
            text = self.accounts.get(account, self.address)[2:].encode()
            return bytes([65]) + b"\x04" + bytes(64) + bytes([len(text)]) + text + b"\x90\x00"
        if ins == 0x0A:
            return b"\x90\x00"
        if ins == 0x04:
            if p1 == 0x00:
                self.signed_payload = b""
            self.signed_payload += data
            depth = self.signed_payload[0]
            tx = self.signed_payload[1 + 4 * depth:]
            if not _complete(tx):
                return b"\x90\x00"
            if self.sign_status != 0x9000:
                return self.sign_status.to_bytes(2, "big")
            v, r, s = self.signature
            return bytes([v]) + r.to_bytes(32, "big") + s.to_bytes(32, "big") + b"\x90\x00"
        return b"\x6d\x00"


def _complete(tx: bytes) -> bool:
    """Whether ``0x02 || rlp(list)`` has fully arrived."""
    if len(tx) < 2:
        return False
    head = tx[1]
    if head < 0xF8:
        return len(tx) >= 2 + head - 0xC0
    size = head - 0xF7
    if len(tx) < 2 + size:
        return False
    return len(tx) >= 2 + size + int.from_bytes(tx[2:2 + size], "big")


class FakeRpc:
    sent: list[bytes] = []
    native = 10**18
    tokens = 10**12
    gas = 21000
    #: Per-address overrides for the account picker: address -> {chain_id: (native, token, nonce)}.
    holdings: dict[str, dict[int, tuple[int, int, int]]] = {}
    down: set[int] = set()

    def __init__(self, chain):
        self.chain = chain

    def _held(self, address):
        if self.chain.chain_id in FakeRpc.down:
            raise evm.RpcError(f"{self.chain.name} RPC unreachable")
        if address in FakeRpc.holdings:
            return FakeRpc.holdings[address].get(self.chain.chain_id, (0, 0, 0))
        return None

    def nonce(self, address):
        held = self._held(address)
        return held[2] if held else 0

    def native_balance(self, address):
        held = self._held(address)
        return held[0] if held else FakeRpc.native

    def token_balance(self, token, address):
        held = self._held(address)
        return held[1] if held else FakeRpc.tokens

    def estimate_gas(self, sender, to, value, data):
        return FakeRpc.gas

    def fees(self):
        return NATIVE["tx"].max_priority_fee_per_gas, NATIVE["tx"].max_fee_per_gas

    def send_raw(self, raw):
        FakeRpc.sent.append(raw)
        return "0x" + "cd" * 32


@pytest.fixture
def device(isolated_state, monkeypatch):
    fake = FakeLedger()
    monkeypatch.setattr(ledger, "_open", lambda: fake)
    monkeypatch.setattr(evm, "Rpc", FakeRpc)
    FakeRpc.sent = []
    FakeRpc.native, FakeRpc.tokens, FakeRpc.gas = 10**18, 10**12, 21000
    FakeRpc.holdings, FakeRpc.down = {}, set()
    with ledger._intents_lock:
        ledger._intents.clear()
    return fake


def _connected(device):
    return ledger.connect({})


def _prepare_native(**overrides):
    args = {"chain": "sepolia", "to": RECIPIENT, "amount": "0.001", **overrides}
    return ledger.prepare_send(args)


# -- transport ----------------------------------------------------------------

def test_long_apdu_is_framed_in_order_and_answered(device):
    transport = ledger.Transport(device)
    path = ledger.derivation_path(0)
    big = evm.Eip1559Tx(1, 0, 1, 2, 21000, RECIPIENT, 0, b"\x01" * 600)
    y_parity, r, s = ledger.sign_transaction(transport, path, big.unsigned())
    sign_apdus = [a for a in device.apdus if a[1] == 0x04]
    payload_length = 21 + len(big.unsigned())  # 21 path bytes, then the tx
    assert len(sign_apdus) == -(-payload_length // 255) == 3
    assert [a[2] for a in sign_apdus] == [0x00, 0x80, 0x80]
    assert all(len(a) - 5 == 255 for a in sign_apdus[:-1])
    assert device.signed_payload[1 + 20:] == big.unsigned()
    assert (y_parity, r, s) == (NATIVE["v"], NATIVE["r"], NATIVE["s"])


@pytest.mark.parametrize(
    "status, message",
    [
        (0x5515, "locked"),
        (0x6985, "Rejected on the Ledger"),
        (0x6A80, "refused the transaction data"),
        (0x6F42, "status 0x6F42"),
    ],
)
def test_status_words_read_as_plain_sentences(device, status, message):
    device.address_status = status
    with pytest.raises(ledger.LedgerError, match=message):
        ledger.get_address(ledger.Transport(device), ledger.derivation_path(0), display=False)


def test_a_decline_is_rejected(device):
    device.address_status = 0x6985
    with pytest.raises(ledger.Rejected):
        ledger.get_address(ledger.Transport(device), ledger.derivation_path(0), display=True)


def test_silence_is_a_timeout_not_a_hang(device):
    transport = ledger.Transport(device)
    device.read = lambda size, timeout_ms=0: []
    with pytest.raises(ledger.LedgerError, match="did not answer in time"):
        transport.exchange(bytes([0xB0, 0x01, 0, 0, 0]))


def test_legacy_v_is_normalized_to_parity(device):
    device.signature = (28, NATIVE["r"], NATIVE["s"])
    y_parity, _, _ = ledger.sign_transaction(
        ledger.Transport(device), ledger.derivation_path(0), NATIVE["tx"].unsigned()
    )
    assert y_parity == 1


def test_derivation_path():
    # Ledger Live's numbering: account n is m/44'/60'/n'/0/0. Checked on a real
    # Ledger Flex, where account 1 matched Ledger Live and the MetaMask-style
    # m/44'/60'/0'/0/1 gave a different address.
    assert ledger.derivation_path(0) == [0x8000002C, 0x8000003C, 0x80000000, 0, 0]
    assert ledger.derivation_path(2) == [0x8000002C, 0x8000003C, 0x80000002, 0, 0]
    assert ledger.path_text(1) == "m/44'/60'/1'/0/0"
    with pytest.raises(ValueError):
        ledger.derivation_path(-1)


# -- connect / status ---------------------------------------------------------

def test_connect_shows_the_address_on_the_device_and_saves_it(device):
    result = _connected(device)
    assert result["address"] == LEDGER_ADDRESS
    address_apdu = next(a for a in device.apdus if a[1] == 0x02)
    assert address_apdu[2] == 0x01  # display on the device
    assert ledger.saved_accounts() == [{"address": LEDGER_ADDRESS, "account_index": 0, "path": "m/44'/60'/0'/0/0"}]
    assert device.closed


def test_connect_needs_the_ethereum_app(device):
    device.app = "BOLOS"
    with pytest.raises(ledger.LedgerError, match="Open the Ethereum app"):
        _connected(device)
    assert ledger.saved_accounts() == []


def test_forget_removes_only_that_account_and_touches_no_device(device, monkeypatch):
    device.accounts[1] = "0x" + "cd" * 20
    ledger.connect({"account_index": 0})
    ledger.connect({"account_index": 1, "nickname": "Savings"})
    opened = []
    monkeypatch.setattr(ledger, "_open", lambda: opened.append(1) or device)
    assert ledger.forget({"ledger_account": "Savings"}) == {"ok": True, "removed": "0x" + "cd" * 20}
    assert [a["address"] for a in ledger.saved_accounts()] == [LEDGER_ADDRESS]
    assert opened == []


def test_status_without_a_device(isolated_state, monkeypatch):
    def missing():
        raise ledger.LedgerError("No Ledger found.")

    monkeypatch.setattr(ledger, "_open", missing)
    assert ledger.status({})["device"] == "not found"


def test_status_reports_the_open_app(device):
    _connected(device)
    result = ledger.status({})
    assert result == {
        "connected_accounts": [{"address": LEDGER_ADDRESS, "account_index": 0, "path": "m/44'/60'/0'/0/0",
                                "ledger_live_name": "Ethereum"}],
        "device": "found",
        "app": "Ethereum",
        "ready": True,
    }


def test_usb_calls_run_one_at_a_time_on_one_thread(device, monkeypatch):
    """hidapi on macOS crashes the process (SIGTRAP in hid_enumerate) when it is
    called from Hermes's changing request threads, so every USB call must run
    on one long-lived thread, never the caller's, one device session at a time."""
    seen: set[int] = set()
    open_now, most_open = 0, 0
    lock = threading.Lock()

    class Tracked(FakeLedger):
        def write(self, data):
            seen.add(threading.get_ident())
            return super().write(data)

        def read(self, size, timeout_ms=0):
            seen.add(threading.get_ident())
            time.sleep(0.001)
            return super().read(size, timeout_ms)

        def close(self):
            nonlocal open_now
            seen.add(threading.get_ident())
            with lock:
                open_now -= 1
            super().close()

    def tracked_open():
        nonlocal open_now, most_open
        seen.add(threading.get_ident())
        with lock:
            open_now += 1
            most_open = max(most_open, open_now)
        return Tracked()

    monkeypatch.setattr(ledger, "_open", tracked_open)
    callers: set[int] = set()
    errors: list[BaseException] = []

    def call(i):
        callers.add(threading.get_ident())
        try:
            if i % 2:
                assert ledger.status({})["ready"] is True
            else:
                assert ledger._with_device(ledger.app_name) == "Ethereum"
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(seen) == 1
    assert not seen & callers
    assert most_open == 1


# -- prepare ------------------------------------------------------------------

def test_prepare_needs_a_connected_ledger(device):
    with pytest.raises(ValueError, match="coinfello_ledger_connect"):
        _prepare_native()


def test_prepare_holds_the_send_and_describes_it(device):
    _connected(device)
    prepared = _prepare_native()
    assert prepared["summary"]["amount"] == "0.001"
    assert prepared["summary"]["symbol"] == "ETH"
    assert prepared["summary"]["max_fee"] == "0.00063"  # 21000 gas at 30 gwei
    assert "Send 0.001 ETH on Sepolia from your Ledger" in prepared["description"]
    assert ledger.recall(prepared["intent_id"]) == prepared["summary"]
    assert FakeRpc.sent == []


def test_prepare_refuses_a_token_the_device_cannot_name(device):
    _connected(device)
    with pytest.raises(ValueError, match="can move ETH, USDC"):
        ledger.prepare_send({"chain": "base", "to": RECIPIENT, "amount": "1", "token": "DEGEN"})
    with pytest.raises(ValueError, match="on Sepolia can move ETH\\."):
        _prepare_native(token="USDC")


def test_prepare_refuses_what_the_ledger_cannot_pay(device):
    _connected(device)
    FakeRpc.native = 10**15  # the amount, but not the fee
    with pytest.raises(ValueError, match="needs more ETH"):
        _prepare_native()
    FakeRpc.native, FakeRpc.tokens = 10**18, 999_999
    with pytest.raises(ValueError, match="does not hold 1 USDC"):
        ledger.prepare_send({"chain": "8453", "to": RECIPIENT, "amount": "1", "token": "usdc"})


# -- send ---------------------------------------------------------------------

def test_send_broadcasts_exactly_what_the_device_signed(device):
    _connected(device)
    prepared = _prepare_native()
    result = ledger.send({"intent_id": prepared["intent_id"]})
    assert FakeRpc.sent == [bytes.fromhex(NATIVE["raw"])]
    tx_hash = evm.transaction_hash(bytes.fromhex(NATIVE["raw"]))
    assert result["ok"] is True and result["transaction_hash"] == tx_hash
    assert result["explorer_link"] == "https://sepolia.etherscan.io/tx/" + tx_hash
    assert ledger.recall(prepared["intent_id"]) is None
    with pytest.raises(ValueError, match="prepare it again"):
        ledger.send({"intent_id": prepared["intent_id"]})


def test_a_failed_broadcast_reports_an_unknown_outcome_with_the_hash(device, monkeypatch):
    # The node may have taken the transaction before the error (a timeout):
    # the result must not read as "not sent", or a second send pays twice.
    _connected(device)
    prepared = _prepare_native()

    def timed_out(self, raw):
        FakeRpc.sent.append(raw)
        raise evm.RpcError("Sepolia RPC unreachable (eth_sendRawTransaction): timed out")

    monkeypatch.setattr(FakeRpc, "send_raw", timed_out)
    result = ledger.send({"intent_id": prepared["intent_id"]})
    tx_hash = evm.transaction_hash(bytes.fromhex(NATIVE["raw"]))
    assert result["ok"] is False and result["outcome_unknown"] is True
    assert result["transaction_hash"] == tx_hash
    assert result["explorer_link"] == "https://sepolia.etherscan.io/tx/" + tx_hash
    assert "timed out" in result["error"]
    assert "Do NOT prepare or send it again" in result["next"]
    assert ledger.recall(prepared["intent_id"]) is None


def test_erc20_send_gives_the_device_the_token_first(device):
    _connected(device)
    FakeRpc.gas = 54167  # 65000 after headroom, as in the vector
    device.signature = (ERC20["v"], ERC20["r"], ERC20["s"])
    prepared = ledger.prepare_send(
        {"chain": "base", "to": "0x" + "11" * 20, "amount": "1", "token": "USDC"}
    )
    ledger.send({"intent_id": prepared["intent_id"]})
    instructions = [a[1] for a in device.apdus if a[0] == 0xE0]
    assert instructions[-2:] == [0x0A, 0x04]
    descriptor = next(a for a in device.apdus if a[1] == 0x0A)[5:]
    assert descriptor[1:5] == b"USDC"
    tx = FakeRpc.sent[0]
    assert tx[:1] == b"\x02"
    # Same calldata and token contract as the eth-account vector.
    assert evm.erc20_transfer_data("0x" + "11" * 20, 1_000_000).hex() in tx.hex()


def test_a_decline_on_the_device_sends_nothing_and_spends_the_intent(device):
    _connected(device)
    prepared = _prepare_native()
    device.sign_status = 0x6985
    with pytest.raises(ledger.Rejected):
        ledger.send({"intent_id": prepared["intent_id"]})
    assert FakeRpc.sent == []
    assert ledger.recall(prepared["intent_id"]) is None


def test_send_refuses_a_different_ledger(device):
    _connected(device)
    prepared = _prepare_native()
    device.address = "0x" + "ef" * 20
    with pytest.raises(ledger.LedgerError, match="not the one connected"):
        ledger.send({"intent_id": prepared["intent_id"]})
    assert FakeRpc.sent == []


def test_an_expired_send_is_refused(device, monkeypatch):
    _connected(device)
    prepared = _prepare_native()
    later = time.monotonic() + ledger.INTENT_TTL_SECONDS + 1
    monkeypatch.setattr(ledger.time, "monotonic", lambda: later)
    assert ledger.recall(prepared["intent_id"]) is None
    with pytest.raises(ValueError, match="expired"):
        ledger.send({"intent_id": prepared["intent_id"]})


# -- the Hermes approval gate -------------------------------------------------

def test_gate_approves_a_live_ledger_send_with_its_own_rule_key(device):
    _connected(device)
    prepared = _prepare_native()
    directive = trades.approval_directive("coinfello_ledger_send", {"intent_id": prepared["intent_id"]})
    assert directive["action"] == "approve"
    assert directive["message"].startswith("Your Ledger, ON-CHAIN: Send 0.001 ETH on Sepolia")
    assert directive["rule_key"] == f"coinfello_ledger_send:{prepared['intent_id']}"


def test_gate_blocks_an_unknown_ledger_send(device):
    directive = trades.approval_directive("coinfello_ledger_send", {"intent_id": "ledger-made-up"})
    assert directive["action"] == "block"


def test_a_ledger_intent_never_runs_through_coinfello_execute(device):
    _connected(device)
    prepared = _prepare_native()
    directive = trades.approval_directive("coinfello_execute", {"intent_id": prepared["intent_id"]})
    assert directive["action"] == "block"


def test_hook_fails_closed_for_ledger_sends(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("coinfello_plugin_init", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "coinfello_plugin_init", module)
    spec.loader.exec_module(module)

    class Broken:
        @staticmethod
        def approval_directive(*_args):
            raise RuntimeError("boom")

    monkeypatch.setattr(module, "_trades", Broken)
    directive = module._require_human_approval("coinfello_ledger_send", {"intent_id": "x"})
    assert directive["action"] == "block"


def test_allowlist_descriptors_match_their_rows():
    for token in ledger.allowlisted_tokens():
        length = token.descriptor[0]
        assert token.descriptor[1:1 + length].decode() == token.ticker
        assert "0x" + token.descriptor[1 + length:21 + length].hex() == token.address
        assert int.from_bytes(token.descriptor[21 + length:25 + length], "big") == token.decimals
        assert int.from_bytes(token.descriptor[25 + length:29 + length], "big") == token.chain_id


# -- several accounts ---------------------------------------------------------

SECOND_ADDRESS = "0x" + "cd" * 20


def _two_accounts(device):
    device.accounts[1] = SECOND_ADDRESS
    ledger.connect({})
    ledger.connect({"account_index": 1})


def test_connecting_another_account_keeps_the_first(device):
    _two_accounts(device)
    assert [(a["account_index"], a["address"], a["path"]) for a in ledger.saved_accounts()] == [
        (0, LEDGER_ADDRESS, "m/44'/60'/0'/0/0"),
        (1, SECOND_ADDRESS, "m/44'/60'/1'/0/0"),
    ]
    ledger.connect({"account_index": 1})  # reconnecting replaces, never duplicates
    assert len(ledger.saved_accounts()) == 2


def test_with_several_accounts_the_sender_must_be_named(device):
    _two_accounts(device)
    with pytest.raises(ValueError, match="Several Ledger accounts are connected"):
        _prepare_native()
    with pytest.raises(ValueError, match="not connected"):
        _prepare_native(from_account="Ethereum 7")
    with pytest.raises(ValueError, match="not connected"):
        _prepare_native(from_account="1")  # a bare number could mean two accounts


@pytest.mark.parametrize("from_account", ["Ethereum 2", "ethereum 2", SECOND_ADDRESS, SECOND_ADDRESS.upper().replace("0X", "0x")])
def test_send_from_the_named_account_signs_on_its_path(device, from_account):
    _two_accounts(device)
    prepared = _prepare_native(from_account=from_account)
    assert prepared["summary"]["from"] == SECOND_ADDRESS
    ledger.send({"intent_id": prepared["intent_id"]})
    sign_apdu = next(a for a in device.apdus if a[1] == 0x04)
    path = sign_apdu[5:5 + 21]
    assert path[0] == 5 and int.from_bytes(path[9:13], "big") == 0x8000_0001
    assert len(FakeRpc.sent) == 1


def test_an_account_saved_before_several_were_kept_still_works(device):
    ledger.state.save_state({"ledger": {"address": LEDGER_ADDRESS, "account_index": 0, "path": "m/44'/60'/0'/0/0"}})
    assert ledger.account_for(None)["address"] == LEDGER_ADDRESS
    device.accounts[1] = SECOND_ADDRESS
    ledger.connect({"account_index": 1})
    assert [a["account_index"] for a in ledger.saved_accounts()] == [0, 1]


# -- connect by address -------------------------------------------------------

def test_connect_by_address_finds_the_account_and_shows_only_it(device):
    device.accounts[1] = SECOND_ADDRESS
    result = ledger.connect({"address": SECOND_ADDRESS.upper().replace("0X", "0x")})
    assert (result["account_index"], result["address"], result["path"]) == (1, SECOND_ADDRESS, "m/44'/60'/1'/0/0")
    address_apdus = [a for a in device.apdus if a[1] == 0x02]
    assert [a[2] for a in address_apdus] == [0x00, 0x00, 0x01]  # two silent reads, then one on screen
    assert [a["account_index"] for a in ledger.saved_accounts()] == [1]


def test_connect_by_address_refuses_an_address_this_ledger_lacks(device):
    with pytest.raises(ledger.LedgerError, match="not among the first 20"):
        ledger.connect({"address": SECOND_ADDRESS})
    assert all(a[2] == 0x00 for a in device.apdus if a[1] == 0x02)  # nothing shown
    assert ledger.saved_accounts() == []


# -- the account picker -------------------------------------------------------

THIRD_ADDRESS = "0x" + "ef" * 20


@pytest.fixture
def three_accounts(device):
    device.accounts[1] = SECOND_ADDRESS
    device.accounts[2] = THIRD_ADDRESS
    FakeRpc.holdings = {
        LEDGER_ADDRESS: {11155111: (5 * 10**16, 0, 1)},          # SepoliaETH only
        SECOND_ADDRESS: {8453: (14 * 10**14, 2_000_000, 0)},     # ETH and USDC on Base
        THIRD_ADDRESS: {},                                        # never used
    }
    return device


def test_accounts_lists_each_with_its_holdings_without_asking_the_device(three_accounts):
    ledger.connect({"address": SECOND_ADDRESS, "nickname": "Savings"})
    three_accounts.apdus.clear()
    listed = ledger.accounts({"count": 3})["accounts"]
    assert all(a[2] == 0x00 for a in three_accounts.apdus if a[1] == 0x02)  # nothing on screen
    assert ledger.saved_accounts()[0]["address"] == SECOND_ADDRESS  # nothing new saved
    first, second, third = listed
    assert (first["ledger_live_name"], first["connected"], first["unused"]) == ("Ethereum", False, False)
    assert first["holdings"] == [{"chain": "Sepolia", "symbol": "ETH", "amount": "0.05", "testnet": True}]
    assert (second["ledger_live_name"], second["nickname"], second["connected"]) == ("Ethereum 2", "Savings", True)
    assert second["holdings"] == [
        {"chain": "Base", "symbol": "ETH", "amount": "0.0014", "testnet": False},
        {"chain": "Base", "symbol": "USDC", "amount": "2", "testnet": False},
    ]
    assert (third["holdings"], third["unused"]) == ([], True)


def test_accounts_reports_a_chain_it_could_not_read(three_accounts):
    FakeRpc.down = {84532}
    third = ledger.accounts({"count": 3})["accounts"][2]
    assert third["unreadable_chains"] == ["Base Sepolia"]
    assert third["unused"] is False  # cannot claim unused without every chain


def test_accounts_reads_balances_in_parallel(three_accounts, monkeypatch):
    # Every chain of every account is read at once: each read waits here until
    # all of them have started, which never happens one at a time.
    gate = threading.Barrier(3 * len(evm.CHAINS), timeout=5)
    read = FakeRpc.native_balance

    def waits_for_the_others(self, address):
        gate.wait()
        return read(self, address)

    monkeypatch.setattr(FakeRpc, "native_balance", waits_for_the_others)
    listed = ledger.accounts({"count": 3})["accounts"]
    assert [a["account_index"] for a in listed] == [0, 1, 2]
    assert [h["symbol"] for h in listed[1]["holdings"]] == ["ETH", "USDC"]


@pytest.mark.parametrize("count, read", [(None, 5), (1, 1), (-3, 1), (99, 20)])
def test_accounts_count_is_bounded(device, count, read):
    FakeRpc.holdings = {}
    assert len(ledger.accounts({"count": count})["accounts"]) == read


# -- nicknames ----------------------------------------------------------------

def test_a_nickname_names_the_sender_everywhere(three_accounts):
    ledger.connect({})
    ledger.connect({"address": SECOND_ADDRESS, "nickname": "  Savings  "})
    assert [a.get("nickname") for a in ledger.saved_accounts()] == [None, "Savings"]
    prepared = ledger.prepare_send({"chain": "base", "to": RECIPIENT, "amount": "1", "token": "USDC",
                                    "from_account": "savings"})
    assert prepared["summary"]["from"] == SECOND_ADDRESS
    assert f"from your Ledger, Savings ({SECOND_ADDRESS})," in prepared["description"]
    directive = trades.approval_directive("coinfello_ledger_send", {"intent_id": prepared["intent_id"]})
    assert "Savings" in directive["message"]


def test_an_unnamed_sender_reads_as_the_pane_names_it(three_accounts):
    ledger.connect({"address": SECOND_ADDRESS})
    prepared = ledger.prepare_send({"chain": "base", "to": RECIPIENT, "amount": "1", "token": "USDC"})
    assert f"from your Ledger, Ethereum 2 ({SECOND_ADDRESS})," in prepared["description"]


def test_reconnecting_keeps_or_renames_the_nickname(three_accounts):
    ledger.connect({"address": SECOND_ADDRESS, "nickname": "Savings"})
    ledger.connect({"address": SECOND_ADDRESS})
    assert ledger.saved_accounts()[0]["nickname"] == "Savings"
    ledger.connect({"address": SECOND_ADDRESS, "nickname": "Trading"})
    assert ledger.saved_accounts()[0]["nickname"] == "Trading"


@pytest.mark.parametrize("nickname, message", [
    ("2", "not a number or an address"),
    ("0xb0ce", "not a number or an address"),
    ("x" * 33, "32 characters"),
    ("ethereum 2", "another account"),
    ("to your Coinbase: account", "letters, digits, spaces"),
    ("Savings\u200b", "letters, digits, spaces"),
    ("Épargne", "letters, digits, spaces"),
])
def test_a_nickname_that_would_be_ambiguous_is_refused_before_the_device_asks(device, nickname, message):
    with pytest.raises(ValueError, match=message):
        ledger.connect({"nickname": nickname})
    assert not device.apdus


def test_a_plain_nickname_with_punctuation_is_kept(device):
    ledger.connect({"nickname": "Cold-storage_2.0"})
    assert ledger.saved_accounts()[0]["nickname"] == "Cold-storage_2.0"


def test_two_accounts_cannot_share_a_nickname(three_accounts):
    ledger.connect({"nickname": "Savings"})
    with pytest.raises(ValueError, match="already names"):
        ledger.connect({"address": SECOND_ADDRESS, "nickname": "savings"})
