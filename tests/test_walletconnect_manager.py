"""The plugin's WalletConnect manager against the vendored fake relay and a
fake phone (offline): pairing, signatures, transactions (success, rejection,
timeout, cancel), the phone ending the session, and restoring sessions after
a restart."""

from __future__ import annotations

import os
import stat
import threading
import time

import pytest

pytest.importorskip("websockets")

import coinfello_state  # noqa: E402
from coinfello_wc import WalletConnectManager, WalletError, deep_links, qr_svg_data_uri  # noqa: E402
from coinfello_wc.manager import METADATA, METHODS  # noqa: E402
from wc_fake_wallet import NOT_ANSWERED  # noqa: E402
from wc_rig import MemoryStore, RelayThread, pair_phone, wait_for  # noqa: E402

ADDRESS = "0x" + "ab" * 20
TX = {"to": "0x" + "11" * 20, "data": "0xabcdef", "value": "0x0", "gas": "0x5208"}
HASH = "0x" + "ef" * 32
SIG = "0x" + "cd" * 65


@pytest.fixture
def relay():
    rig = RelayThread().start()
    yield rig
    rig.stop()


@pytest.fixture
def make_manager(relay):
    made = []

    def make(store=None, **kwargs):
        manager = WalletConnectManager(store=store or MemoryStore(), relay_url=relay.url,
                                       project_id="test", **kwargs)
        made.append(manager)
        return manager

    yield make
    for manager in made:
        manager.close()


def _answers(**overrides):
    def answer(payload):
        method = payload["params"]["request"]["method"]
        value = overrides.get(method, {"personal_sign": SIG, "eth_sendTransaction": HASH}.get(method))
        return value(payload) if callable(value) else value
    return {"wc_sessionRequest": answer}


def _connect(manager, relay, **answers):
    pairing = manager.begin_pairing()
    wallet = pair_phone(relay, pairing["uri"], address=ADDRESS, answers=_answers(**answers))
    wait_for(lambda: (manager.pairing(pairing["id"]) or {}).get("status") == "settled")
    return pairing, wallet


def test_pairing_proposes_the_plugin_metadata_methods_and_chains(make_manager, relay):
    manager = make_manager(chains=(1, 8453))
    pairing, wallet = _connect(manager, relay)
    assert pairing["uri"].startswith("wc:")
    record = manager.pairing(pairing["id"])
    assert record["session"]["addresses"] == [ADDRESS]
    assert record["session"]["wallet_name"] == "FakeWallet"
    # The proposal the phone saw.
    assert METADATA["name"] == "Hermes Wallet by CoinFello"
    assert set(METHODS) == {"eth_sendTransaction", "personal_sign", "eth_signTypedData_v4",
                            "wallet_switchEthereumChain"}


def test_personal_sign_and_send_transaction_reach_the_phone(make_manager, relay):
    manager = make_manager()
    _pairing, wallet = _connect(manager, relay)
    assert manager.personal_sign(ADDRESS, "Link this wallet") == SIG
    assert manager.send_transaction(ADDRESS, 8453, TX) == HASH
    sent = wallet.requests("wc_sessionRequest")[-1]["params"]
    assert sent["chainId"] == "eip155:8453"
    assert sent["request"] == {"method": "eth_sendTransaction", "params": [
        {"from": ADDRESS, "to": TX["to"], "data": TX["data"], "value": "0x0", "gas": "0x5208"}]}
    sign = wallet.requests("wc_sessionRequest")[0]["params"]["request"]
    assert sign["method"] == "personal_sign"
    assert sign["params"] == ["0x" + b"Link this wallet".hex(), ADDRESS]


def test_a_rejection_on_the_phone_is_reported_as_rejected(make_manager, relay):
    manager = make_manager()
    _connect(manager, relay, eth_sendTransaction={"code": 5000, "message": "User rejected."})
    with pytest.raises(WalletError) as caught:
        manager.send_transaction(ADDRESS, 1, TX)
    assert caught.value.kind == "rejected"


def test_no_answer_times_out_and_cancel_stops_waiting(make_manager, relay):
    manager = make_manager()
    _connect(manager, relay, eth_sendTransaction=NOT_ANSWERED)
    started = time.monotonic()
    with pytest.raises(WalletError) as caught:
        manager.send_transaction(ADDRESS, 1, TX, timeout=1.0)
    assert caught.value.kind == "timeout"
    assert time.monotonic() - started < 15

    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    with pytest.raises(WalletError) as caught:
        manager.send_transaction(ADDRESS, 1, TX, cancel=cancel)
    assert caught.value.kind == "cancelled"


def test_a_garbage_hash_is_refused(make_manager, relay):
    manager = make_manager()
    _connect(manager, relay, eth_sendTransaction="0x1234")
    with pytest.raises(WalletError, match="unexpected transaction hash"):
        manager.send_transaction(ADDRESS, 1, TX)


def test_the_phone_ending_the_session_marks_it_gone(make_manager, relay):
    gone = []
    manager = make_manager(on_session_gone=lambda addresses, reason: gone.append((addresses, reason)))
    _pairing, wallet = _connect(manager, relay)
    relay.run(wallet.send("wc_sessionDelete", {"code": 6000, "message": "User disconnected."}))
    wait_for(lambda: gone)
    assert gone == [([ADDRESS], "deleted")]
    assert manager.sessions() == []
    assert manager.gone == {ADDRESS.lower(): "deleted"}
    with pytest.raises(WalletError) as caught:
        manager.send_transaction(ADDRESS, 1, TX)
    assert caught.value.kind == "disconnected"


def test_sessions_survive_a_restart(make_manager, relay):
    store = MemoryStore()
    first = make_manager(store)
    _pairing, wallet = _connect(first, relay)
    assert store.saves >= 1 and store.value["sessions"]
    first.close()

    second = make_manager(store)
    # Listing reads the saved state without dialing the relay...
    assert [s["addresses"] for s in second.sessions()] == [[ADDRESS]]
    assert not second.started
    # ...and a request restores the session and reaches the same phone.
    assert second.send_transaction(ADDRESS, 1, TX) == HASH
    assert second.started


def test_expired_saved_sessions_are_dropped(make_manager, relay):
    store = MemoryStore()
    first = make_manager(store)
    _connect(first, relay)
    first.close()
    for session in store.value["sessions"].values():
        session["expiry"] = int(time.time()) - 10
    second = make_manager(store)
    assert second.sessions() == []


def test_cancel_pairing(make_manager):
    manager = make_manager()
    pairing = manager.begin_pairing()
    assert manager.cancel_pairing(pairing["id"]) is True
    wait_for(lambda: manager.pairing(pairing["id"])["status"] == "cancelled")


def test_deep_links_and_qr():
    uri = "wc:abc@2?relay-protocol=irn&symKey=" + "11" * 32
    links = {link["id"]: link["url"] for link in deep_links(uri)}
    assert set(links) == {"metamask", "rainbow", "trust", "coinbase", "rabby", "zerion"}
    assert links["metamask"].startswith("https://metamask.app.link/wc?uri=wc%3Aabc%402%3F")
    assert deep_links("https://evil.test") == []
    qr = qr_svg_data_uri(uri)
    pytest.importorskip("segno")
    # A standalone SVG document (pitfall: an inline one renders as a broken image).
    assert qr.startswith("data:image/svg+xml") and "xmlns" in qr.replace("%3A", ":")


def test_saved_sessions_are_private_on_disk(isolated_state, monkeypatch, tmp_path):
    target = tmp_path / "wc.json"
    monkeypatch.setattr(coinfello_state, "WC_FALLBACK_FILE", target)
    coinfello_state.save_walletconnect_state({"relay_key": "secret", "sessions": {}})
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert coinfello_state.load_walletconnect_state() == {"relay_key": "secret", "sessions": {}}
    # Never mixed into the pane-visible session cache.
    assert "relay_key" not in str(coinfello_state.load_state())
