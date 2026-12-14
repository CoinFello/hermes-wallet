"""Phone wallets end to end, offline: the mock CoinFello server (accounts on),
the vendored fake WalletConnect relay and a fake phone.

Connect (pairing -> one link signature -> account appears), trading
(prepare -> Hermes approval prompt -> each transaction on the phone, the
approval mined before the swap -> record_external_execution), and every way
it can stop: a rejection mid-way, no answer, a cancel, a lapsed intent, a
phone that disconnected, a scheduled run.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("websockets")

import coinfello_accounts as accounts  # noqa: E402
import coinfello_core as core  # noqa: E402
import coinfello_trades as trades  # noqa: E402
import coinfello_wc as wc  # noqa: E402
from conftest import PHONE, PHONE_INTENT, PRIVY, phone_account, privy_account  # noqa: E402
from wc_fake_wallet import NOT_ANSWERED  # noqa: E402
from wc_rig import MemoryStore, RelayThread, pair_phone, wait_for  # noqa: E402

API_FILE = Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
SIG = "0x" + "cd" * 65


@pytest.fixture
def relay():
    rig = RelayThread().start()
    yield rig
    rig.stop()


@pytest.fixture
def server(mock_mcp, isolated_state, monkeypatch, relay):
    host, port = mock_mcp.server_address[:2]
    monkeypatch.setattr(core, "mcp_url", lambda: f"http://{host}:{port}/api/mcp")
    core.save_state({"signed_in": True, "test_grant": "tok-live", "wallet_address": PRIVY})
    mock_mcp.mock_state.update(actions=True, accounts=True)
    manager = wc.WalletConnectManager(store=MemoryStore(), relay_url=relay.url, project_id="test")
    wc.set_manager(manager)
    monkeypatch.setattr(accounts, "RECEIPT_POLL_SECONDS", 0.05)
    accounts.invalidate()
    with trades._intents_lock:
        trades._intents.clear()
    yield mock_mcp
    wc.set_manager(None)
    accounts.invalidate()


class Phone:
    """A fake phone: answers personal_sign, and eth_sendTransaction per
    ``plan`` (a list of 'ok' / 'reject' / 'silent'), recording the order of
    events together with the receipt reads."""

    def __init__(self, events, plan=None):
        self.events = events
        self.plan = list(plan or [])
        self.count = 0

    def answer(self, payload):
        request = payload["params"]["request"]
        if request["method"] == "personal_sign":
            self.events.append(("sign", request["params"][1]))
            return SIG
        self.count += 1
        step = self.plan.pop(0) if self.plan else "ok"
        tx = request["params"][0]
        self.events.append(("send", tx["data"][:10], payload["params"]["chainId"]))
        if step == "reject":
            return {"code": 5000, "message": "User rejected."}
        if step == "silent":
            return NOT_ANSWERED
        return "0x" + f"{self.count:02x}" * 32


def _connect_phone(relay, events, plan=None):
    job = accounts.start_connect()
    phone = Phone(events, plan)
    wallet = pair_phone(relay, job["uri"], address=PHONE, answers={"wc_sessionRequest": phone.answer})
    wait_for(lambda: accounts.connect_status(job["id"])["status"] in ("done", "failed", "rejected_signature"))
    return job, phone, wallet


def _receipts(monkeypatch, events, status="0x1"):
    def read(chain_id, tx_hash):
        events.append(("receipt", tx_hash))
        return {"status": status(tx_hash) if callable(status) else status}

    monkeypatch.setattr(accounts, "receipt_reader", read)


# -- connecting -------------------------------------------------------------------

def test_connect_links_the_phone_with_one_signature(server, relay):
    events = []
    job, _phone, _wallet = _connect_phone(relay, events)
    done = accounts.connect_status(job["id"])
    assert done["status"] == "done", done
    assert done["linked"] == [PHONE]
    assert job["qr_svg"].startswith("data:image/svg+xml") and len(job["deep_links"]) == 6
    assert "moves no funds" in job["link_note"]
    # One signature, of the server's own challenge, verified by the server.
    assert events == [("sign", PHONE)]
    assert server.mock_state["link_signatures"] == [(PHONE, SIG)]
    linked = [a for a in accounts.accounts_model(refresh=True)["accounts"] if a["kind"] == "walletconnect"]
    assert [(a["address"], a["status"], a["wallet_name"]) for a in linked] == [(PHONE, "connected", "FakeWallet")]


def test_reconnecting_a_linked_wallet_needs_no_new_signature(server, relay):
    server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    events = []
    job, _phone, _wallet = _connect_phone(relay, events)
    assert accounts.connect_status(job["id"])["status"] == "done"
    assert events == [] and server.mock_state["link_signatures"] == []


def test_a_declined_link_signature_links_nothing_and_drops_the_connection(server, relay, monkeypatch):
    events = []
    job = accounts.start_connect()
    pair_phone(relay, job["uri"], address=PHONE, answers={
        "wc_sessionRequest": lambda payload: {"code": 4001, "message": "User rejected the request."}})
    wait_for(lambda: accounts.connect_status(job["id"])["status"] not in ("waiting", "linking", "signing"))
    status = accounts.connect_status(job["id"])
    assert status["status"] == "rejected_signature"
    assert "Nothing moved" in status["user_message"]
    wait_for(lambda: accounts.manager().sessions() == [])
    assert not [a for a in server.mock_state["accounts_list"] if a["kind"] == "walletconnect"]


def test_cancel_before_the_phone_scans(server):
    job = accounts.start_connect()
    assert accounts.cancel_connect(job["id"])["status"] == "cancelled"
    wait_for(lambda: accounts.connect_status(job["id"])["status"] == "cancelled")


def test_the_phone_ending_the_session_leaves_the_wallet_listed_but_disconnected(server, relay):
    events = []
    _job, _phone, wallet = _connect_phone(relay, events)
    relay.run(wallet.send("wc_sessionDelete", {"code": 6000, "message": "User disconnected."}))
    wait_for(lambda: accounts.manager().sessions() == [])
    phone = [a for a in accounts.accounts_model(refresh=True)["accounts"] if a["kind"] == "walletconnect"][0]
    assert phone["status"] == "disconnected" and "reconnect" in phone["status_note"]
    accounts.set_active(PHONE)
    assert core.portfolio()["total_text"]  # reads still work for a disconnected phone
    trades.prepare_swap({"from_chain_id": 8453, "from_token": "USDC", "to_token": "ETH", "amount": "10"})
    with pytest.raises(RuntimeError, match="not connected to Hermes, so nothing was sent"):
        trades.execute(PHONE_INTENT)
    assert server.mock_state["recorded"] == {}


# -- trading from the phone ----------------------------------------------------------

def _swap_from_phone(server, relay, monkeypatch, plan=None, receipt="0x1"):
    events = []
    _connect_phone(relay, events, plan)
    events.clear()
    _receipts(monkeypatch, events, receipt)
    accounts.set_active(PHONE)
    prepared = trades.prepare_swap({"from_chain_id": 8453, "from_token": "USDC", "to_token": "ETH", "amount": "10"})
    return prepared, events


def test_swap_approval_mines_before_the_swap_is_sent_then_it_is_recorded(server, relay, monkeypatch):
    prepared, events = _swap_from_phone(server, relay, monkeypatch)
    assert _sent_args(server, "prepare_swap")["account"] == PHONE
    assert prepared["signing"] == "external" and prepared["transaction_count"] == 2
    directive = trades.approval_directive("coinfello_execute", {"intent_id": PHONE_INTENT})
    assert directive["action"] == "approve"
    assert directive["message"] == (
        "CoinFello, ON-CHAIN from FakeWallet (0xAbAb…AbAb): Swap 10 USDC for at least 0.003 ETH on Base. "
        "You will confirm 2 transactions in FakeWallet on your phone.")
    result = trades.execute(PHONE_INTENT)
    approve_hash, swap_hash = "0x" + "01" * 32, "0x" + "02" * 32
    assert events == [
        ("send", "0x095ea7b3", "eip155:8453"), ("receipt", approve_hash),
        ("send", "0x5ae401dc", "eip155:8453"), ("receipt", swap_hash),
    ]
    assert result["ok"] is True and result["kind"] == "phone"
    assert result["transaction_hashes"] == [approve_hash, swap_hash]
    assert server.mock_state["recorded"] == {PHONE_INTENT: [approve_hash, swap_hash]}
    assert result["user_message"].startswith("Done: 2 of 2 transactions sent from FakeWallet.")
    # Each intent runs once.
    with pytest.raises(ValueError):
        trades.execute(PHONE_INTENT)


def _sent_args(server, tool):
    return [args for name, args in server.mock_state["tool_calls"] if name == tool][-1]


def test_a_rejection_mid_way_stops_and_says_exactly_what_was_sent(server, relay, monkeypatch):
    _prepared, events = _swap_from_phone(server, relay, monkeypatch, plan=["ok", "reject"])
    result = trades.execute(PHONE_INTENT)
    assert result["ok"] is False and result["status"] == "rejected"
    approve_hash = "0x" + "01" * 32
    assert result["transaction_hashes"] == [approve_hash]
    assert result["not_sent"] == ["swap"]
    assert server.mock_state["recorded"] == {PHONE_INTENT: [approve_hash]}
    message = result["user_message"]
    assert message.startswith("Transaction 2 of 2 was rejected in FakeWallet.")
    assert "1. approve 0x0101…0101 (confirmed)" in message
    assert "Not sent: swap." in message
    assert "approval from the first step stays in place" in message


def test_a_reverted_approval_never_sends_the_swap(server, relay, monkeypatch):
    _prepared, events = _swap_from_phone(server, relay, monkeypatch, receipt="0x0")
    result = trades.execute(PHONE_INTENT)
    assert [e for e in events if e[0] == "send"] == [("send", "0x095ea7b3", "eip155:8453")]
    assert result["status"] == "failed" and "failed on-chain" in result["user_message"]


def test_no_answer_from_the_phone_times_out_cleanly(server, relay, monkeypatch):
    monkeypatch.setattr(accounts, "PHONE_SECONDS", 1.0)
    _prepared, events = _swap_from_phone(server, relay, monkeypatch, plan=["silent"])
    started = time.monotonic()
    result = trades.execute(PHONE_INTENT)
    assert time.monotonic() - started < 20
    assert result["status"] == "timeout" and result["transaction_hashes"] == []
    assert "Nothing was sent." in result["user_message"]
    assert server.mock_state["recorded"] == {}  # nothing to record


def test_a_lapsed_intent_is_still_sent_and_the_server_refusal_is_surfaced(server, relay, monkeypatch):
    server.mock_state["record_refuses"] = True
    _prepared, _events = _swap_from_phone(server, relay, monkeypatch)
    result = trades.execute(PHONE_INTENT)
    assert result["ok"] is True and len(result["transaction_hashes"]) == 2
    assert result["record_error"] == "This confirmation expired or was already used."
    assert "CoinFello did not record it" in result["user_message"]


def test_a_scheduled_run_cannot_trade_from_a_phone(server, relay, monkeypatch):
    _prepared, events = _swap_from_phone(server, relay, monkeypatch)
    monkeypatch.setattr(trades, "_surface", lambda: "cron")
    with pytest.raises(RuntimeError, match="cannot trade from a scheduled run"):
        trades.execute(PHONE_INTENT)
    assert [e for e in events if e[0] == "send"] == []


# -- the pane's routes ------------------------------------------------------------------

@pytest.fixture
def client(server):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("coinfello_plugin_api_phone", API_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/api")
    return TestClient(app)


def test_pane_send_from_a_phone_runs_as_a_job_with_progress_and_cancel(server, relay, monkeypatch, client):
    events = []
    _connect_phone(relay, events, plan=["silent"])
    _receipts(monkeypatch, events)
    assert client.post("/api/accounts/active", json={"address": PHONE}).json()["active_account"] == PHONE
    prepared = client.post("/api/send/prepare", json={
        "chain_id": 8453, "token": "0xUSDC", "amount": "25.5",
        "recipient": "0x1111111111111111111111111111111111111111"}).json()
    assert prepared["signing"] == "external" and prepared["wallet_name"] == "FakeWallet"
    assert prepared["phone_note"] == "You will confirm 1 transaction in FakeWallet on your phone."
    started = client.post("/api/intent/execute", json={"intent_id": prepared["intent_id"]}).json()
    assert started["external"] is True and started["job"]["total"] == 1
    job_id = started["job"]["id"]
    wait_for(lambda: client.get(f"/api/phone/job/{job_id}").json()["index"] == 1)
    assert client.get(f"/api/phone/job/{job_id}").json()["phase"] == "phone"
    client.post(f"/api/phone/job/{job_id}/cancel")
    wait_for(lambda: client.get(f"/api/phone/job/{job_id}").json()["status"] == "cancelled")
    final = client.get(f"/api/phone/job/{job_id}").json()
    assert "If your phone still shows a request, reject it there." in final["user_message"]


def test_pane_mode_routes(server, client):
    lowered = client.post("/api/accounts/mode", json={"account": PRIVY, "mode": "manual"}).json()
    assert lowered["status"] == "applied"
    raised = client.post("/api/accounts/mode", json={"account": PRIVY, "mode": "automation"}).json()
    assert raised["status"] == "approval_required"
    assert client.post("/api/accounts/mode/poll").json()["status"] == "pending"
    assert client.post("/api/accounts/mode/cancel").json()["ok"] is True
    bad = client.post("/api/accounts/mode", json={"account": PRIVY, "mode": "turbo"})
    assert bad.status_code == 422


def test_pane_routes_on_todays_server(mock_mcp, isolated_state, monkeypatch, relay):
    host, port = mock_mcp.server_address[:2]
    monkeypatch.setattr(core, "mcp_url", lambda: f"http://{host}:{port}/api/mcp")
    core.save_state({"signed_in": True, "test_grant": "tok-live", "wallet_address": PRIVY})
    accounts.invalidate()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("coinfello_plugin_api_old", API_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/api")
    api = TestClient(app)
    model = api.get("/api/accounts").json()
    assert model["supported"] is False and model["can_connect_wallet"] is False
    assert api.post("/api/walletconnect/connect").json() == {
        "ok": False, "error": "Connecting a phone wallet needs a CoinFello server update.",
        "kind": "server"}
