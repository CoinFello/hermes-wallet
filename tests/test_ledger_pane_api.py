"""The pane's Ledger routes (coinfello-pm#1320).

The contract under test:
  - listing connected accounts never opens the USB device unless asked;
  - a pane send is prepared from the chosen account with exactly what was typed;
  - a Ledger account's balances come from each chain, never from CoinFello;
  - removing an account forgets only it;
  - device problems come back as errors, not exceptions.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

import coinfello_core as core
import coinfello_ledger as ledger
from test_ledger import LEDGER_ADDRESS, FakeLedger

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

RECIPIENT = "0x" + "66" * 20
BASE = "/api/plugins/coinfello"


@pytest.fixture
def device(isolated_state, monkeypatch):
    fake = FakeLedger()
    opened = []

    def open_device():
        opened.append(1)
        return fake

    monkeypatch.setattr(ledger, "_open", open_device)
    fake.opened = opened
    return fake


@pytest.fixture
def api(device, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "coinfello_plugin_api", Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    app = fastapi.FastAPI()
    app.include_router(module.router, prefix=BASE)
    return TestClient(app)


def test_listing_accounts_never_opens_the_device(api, device):
    ledger.connect({"account_index": 0})
    device.opened.clear()
    response = api.get(f"{BASE}/ledger").json()
    assert response["ok"] is True
    assert [a["address"] for a in response["accounts"]] == [LEDGER_ADDRESS]
    assert "device" not in response
    assert device.opened == []


def test_asking_for_the_device_reports_the_open_app(api, device):
    response = api.get(f"{BASE}/ledger?device=true").json()
    assert response["device"]["ready"] is True
    assert response["device"]["app"] == "Ethereum"


def test_pane_send_prepares_what_was_typed_from_the_chosen_account(api, device, monkeypatch):
    ledger.connect({"account_index": 0})
    seen = {}

    def prepare_send(args):
        seen.update(args)
        return {"ok": True, "intent_id": "ledger-1"}

    monkeypatch.setattr(ledger, "prepare_send", prepare_send)
    response = api.post(
        f"{BASE}/ledger/send/prepare",
        json={"ledger_account": LEDGER_ADDRESS, "chain": "Base", "token": "USDC", "amount": "0.1", "to": RECIPIENT},
    ).json()
    assert response["ok"] is True
    assert seen == {"chain": "Base", "to": RECIPIENT, "amount": "0.1", "token": "USDC", "from_account": LEDGER_ADDRESS}


def test_pane_wallet_reads_the_chain_and_tells_coinfello_nothing(api, device, monkeypatch):
    ledger.connect({"account_index": 0})
    held = [{"chain": "Base", "symbol": "ETH", "amount": "0.01", "testnet": False}]

    def holdings(address):
        assert address == LEDGER_ADDRESS
        return held, True, ["Sepolia"]

    def no_coinfello(*_args, **_kwargs):
        raise AssertionError("CoinFello must not hear about a Ledger address")

    monkeypatch.setattr(ledger, "_holdings", holdings)
    monkeypatch.setattr(core, "call", no_coinfello)
    response = api.get(f"{BASE}/ledger/wallet?ledger_account={LEDGER_ADDRESS}").json()
    assert response["ok"] is True
    assert response["address"] == LEDGER_ADDRESS
    assert response["holdings"] == held
    assert response["unreadable"] == ["Sepolia"]
    assert "qr_svg" in response


def test_forget_removes_the_account(api, device):
    ledger.connect({"account_index": 0})
    response = api.post(f"{BASE}/ledger/forget", json={"ledger_account": LEDGER_ADDRESS}).json()
    assert response == {"ok": True, "removed": LEDGER_ADDRESS}
    assert api.get(f"{BASE}/ledger").json()["accounts"] == []


def test_device_problems_come_back_as_errors_not_exceptions(api, device):
    device.app = "Bitcoin"
    response = api.post(f"{BASE}/ledger/connect", json={"account_index": 0}).json()
    assert response["ok"] is False and response["device"] is True
    assert "Ethereum app" in response["error"]
