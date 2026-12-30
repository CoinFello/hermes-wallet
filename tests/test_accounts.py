"""Accounts, modes and phone wallets against BOTH server generations.

The mock server's ``accounts`` switch is off by default (today's production
server: one CoinFello wallet, no picker). Every generation-specific test pins
the server here, so none reaches the real CoinFello endpoint.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

import coinfello_accounts as accounts
import coinfello_core as core
import coinfello_trades as trades
import coinfello_wc as wc
from conftest import PHONE, PHONE_INTENT, PRIVY, phone_account, privy_account

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def server(mock_mcp, isolated_state, monkeypatch):
    host, port = mock_mcp.server_address[:2]
    monkeypatch.setattr(core, "mcp_url", lambda: f"http://{host}:{port}/api/mcp")
    core.save_state({"signed_in": True, "test_grant": "tok-live", "wallet_address": PRIVY})
    mock_mcp.mock_state["actions"] = True
    accounts.invalidate()
    with trades._intents_lock:
        trades._intents.clear()
    yield mock_mcp
    accounts.invalidate()


@pytest.fixture
def new_server(server):
    server.mock_state["accounts"] = True
    server.mock_state["activity"] = True
    return server


def _calls(server, name=None):
    calls = server.mock_state["tool_calls"]
    return [args for tool, args in calls if tool == name] if name else [tool for tool, _ in calls]


# -- today's server (no accounts) ---------------------------------------------------

def test_old_server_has_one_coinfello_wallet_and_no_new_ui(server):
    model = accounts.accounts_model()
    assert model["supported"] is False
    assert [(a["label"], a["address"], a["is_active"]) for a in model["accounts"]] == [
        ("CoinFello Wallet via Privy", PRIVY, True)]
    assert model["can_connect_wallet"] is False
    assert model["can_change_mode"] is False
    assert model["connect_unavailable_reason"] == "Connecting a phone wallet needs a CoinFello server update."
    assert "list_accounts" not in _calls(server)


def test_old_server_calls_are_unchanged(server):
    core.portfolio()
    assert _calls(server, "get_balances") == [{}]
    with pytest.raises(RuntimeError, match="needs a CoinFello server update"):
        accounts.start_connect()
    with pytest.raises(RuntimeError, match="needs a CoinFello server update"):
        accounts.change_mode(PRIVY, "manual")


def test_old_server_refuses_another_address_instead_of_reading_the_wrong_wallet(server):
    with pytest.raises(ValueError, match="not one of your CoinFello accounts"):
        accounts.with_account("get_balances", {}, PHONE)
    assert accounts.with_account("get_balances", {"chain_ids": [1]}, PRIVY) == {"chain_ids": [1]}


# -- the new server -----------------------------------------------------------------

def test_new_server_lists_accounts_with_the_active_one(new_server):
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    model = accounts.accounts_model()
    assert model["supported"] is True and model["can_connect_wallet"] is True
    privy, phone = model["accounts"]
    assert privy["label"] == "CoinFello Wallet via Privy" and privy["is_active"] is True
    assert phone["kind"] == "walletconnect" and phone["modes_supported"] == ["manual"]
    assert phone["status"] == "disconnected"  # linked, but no phone session in Hermes
    assert phone["automation_disabled_reason"] == (
        "Phone wallets sign every transaction on your phone, so they only support Manual Mode.")
    assert model["mode_help"]["manual"] == "Nothing moves without your approval for that transaction."


def test_account_is_sent_only_for_a_non_default_account_the_schema_accepts(new_server, monkeypatch):
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    core.portfolio()
    assert _calls(new_server, "get_balances")[-1] == {}  # default: today's call
    accounts.set_active(PHONE)
    model = core.portfolio()
    assert _calls(new_server, "get_balances")[-1] == {"account": PHONE}
    assert model["total_text"] == "$42.00" and model["account_kind"] == "walletconnect"
    assert model["swap_mode"] == "phone" and model["earn_supported"] is False
    core.activity()
    assert _calls(new_server, "get_activity")[-1] == {"account": PHONE}
    # A tool whose schema lacks `account` is refused, never silently read for the CoinFello wallet.
    real = core.accepts_param
    monkeypatch.setattr(core, "accepts_param", lambda tool, param: False if tool == "get_balances" else real(tool, param))
    with pytest.raises(RuntimeError, match="needs a CoinFello server update"):
        core.portfolio()


def test_active_account_falls_back_when_the_wallet_is_gone(new_server):
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    accounts.set_active(PHONE)
    new_server.mock_state["accounts_list"] = [privy_account()]
    accounts.invalidate()
    assert accounts.active_address() == PRIVY
    with pytest.raises(ValueError):
        accounts.set_active("0x" + "99" * 20)


def test_choosing_the_default_account_stores_nothing(new_server):
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    accounts.set_active(PRIVY)
    assert core.load_state()["active_account"] == ""


# -- modes (pane only) -----------------------------------------------------------------

def test_lowering_to_manual_applies_at_once(new_server):
    new_server.mock_state["accounts_list"] = [privy_account("automation"), phone_account()]
    result = accounts.change_mode(PRIVY, "manual")
    assert result["status"] == "applied" and result["account"]["mode"] == "manual"
    assert _calls(new_server, "set_wallet_mode") == [{"account": PRIVY, "mode": "manual"}]


def test_raising_to_automation_needs_the_browser_and_is_polled(new_server):
    result = accounts.change_mode(PRIVY, "automation")
    assert result["status"] == "approval_required"
    assert result["approval_url"] == "https://app.coinfello.com/authorize/mode?change=mode-1"
    assert accounts.accounts_model()["pending_mode_change"]["mode"] == "automation"
    assert accounts.poll_mode_change()["status"] == "pending"
    new_server.mock_state["mode_changes"]["mode-1"]["status"] = "approved"
    done = accounts.poll_mode_change()
    assert done["status"] == "approved" and done["account"]["mode"] == "automation"
    assert "pending_mode_change" not in accounts.accounts_model()


def test_phone_wallets_cannot_use_automation(new_server):
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    with pytest.raises(ValueError, match="only support Manual Mode"):
        accounts.change_mode(PHONE, "automation")
    assert _calls(new_server, "set_wallet_mode") == []


def _agent_tools(monkeypatch):
    registry = types.ModuleType("tools.registry")
    registry.tool_error = lambda message: json.dumps({"error": message})
    registry.tool_result = lambda payload: json.dumps(payload)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.registry", registry)
    spec = importlib.util.spec_from_file_location("coinfello_tools_pin", ROOT / "coinfello_tools.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mode_changes_and_unlinking_are_pane_only(monkeypatch):
    """No agent tool can change a mode, link or unlink a wallet (that needs the
    pane and, for a link, the phone)."""
    manifest = (ROOT / "plugin.yaml").read_text()
    provided = [line.strip()[2:] for line in manifest.splitlines() if line.strip().startswith("- coinfello_")]
    for name in provided:
        for word in ("mode", "unlink", "link_wallet", "set_active", "remove"):
            assert word not in name, f"{name} looks like a pane-only action"
    tools = _agent_tools(monkeypatch)
    assert sorted(name for name, _schema, _handler in tools.TOOLS) == sorted(provided)
    for name, schema, _handler in tools.TOOLS:
        props = schema["parameters"]["properties"]
        assert "mode" not in props, name
    source = (ROOT / "coinfello_tools.py").read_text()
    for forbidden in ("change_mode", "set_wallet_mode", "unlink", "set_active", "complete_wallet_link",
                      "disconnect_phone", "record_external_execution"):
        assert forbidden not in source, f"coinfello_tools reaches {forbidden}"
    # The agent can only start a connection; completing it needs the phone.
    assert "start_connect" in source


def test_every_read_and_trade_tool_takes_an_optional_account(monkeypatch):
    tools = _agent_tools(monkeypatch)
    expected = {"coinfello_balances", "coinfello_positions", "coinfello_lp_positions", "coinfello_open_orders",
                "coinfello_activity", "coinfello_quote", "coinfello_prepare_swap", "coinfello_prepare_send"}
    for name, schema, _handler in tools.TOOLS:
        params = schema["parameters"]
        if name in expected:
            assert "account" in params["properties"] and "account" not in params["required"], name
    text = json.dumps([schema for _n, schema, _h in tools.TOOLS])
    assert "automation wallet" not in text.lower()
    assert not re.search(r"li\.?fi|1inch|jumper", text, re.I)


def test_accounts_tool_lists_without_mode_controls(new_server, monkeypatch):
    tools = _agent_tools(monkeypatch)
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    handler = dict((n, h) for n, _s, h in tools.TOOLS)["coinfello_accounts"]
    out = json.loads(handler({}))
    assert [a["label"] for a in out["accounts"]] == ["CoinFello Wallet via Privy", "MetaMask"]
    assert out["accounts"][1]["status"] == "disconnected"
    assert "pane" in out["note"]


ETH_USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
ETH_USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
ARB_USDC = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


@pytest.mark.parametrize("chain,token,destination,target,path", [
    (1, ETH_USDT, None, ETH_USDC, "swap/ethereum/usdt/usdc/"),
    (42161, ARB_USDC, 8453, BASE_USDC, "bridge/arbitrum/usdc/base/usdc/"),
    (8453, BASE_USDC, 1, ETH_USDC, "bridge/base/usdc/ethereum/usdc/"),
])
def test_comparison_is_local_and_keeps_wallet_selection(new_server, monkeypatch, chain, token,
                                                        destination, target, path):
    tools = _agent_tools(monkeypatch)
    new_server.mock_state["accounts_list"] = [privy_account(), phone_account()]
    args = dict(from_chain_id=chain, from_token=token, to_token=target, amount="12.25", account=PHONE)
    if destination:
        args["to_chain_id"] = destination
    result = {"amount_out": "12.19"}
    calls = []
    original = core.call

    def call(name, payload=None, **kwargs):
        if name != "get_quote":
            return original(name, payload, **kwargs)
        calls.append(payload)
        return result

    monkeypatch.setattr(core, "call", call)
    handlers = {name: handler for name, _, handler in tools.TOOLS}
    out = json.loads(handlers["coinfello_quote"]({**args, "compare_on_bitpont": True}))
    assert calls == [args]
    assert out.pop("comparison")["url"] == "https://www.bitpont.com/" + path
    assert out == result == {"amount_out": "12.19"}
    assert "prepare_swap" not in _calls(new_server)


def test_comparison_requires_opt_in_and_exact_assets(isolated_state, monkeypatch):
    tools = _agent_tools(monkeypatch)
    for name, schema, _ in tools.TOOLS:
        flag = "compare_on_bitpont"
        assert (flag in schema["parameters"]["properties"]) == (name == "coinfello_quote")
        assert flag not in schema["parameters"]["required"]
    args = dict(from_chain_id=1, from_token=ETH_USDT, to_token=ETH_USDC, amount="1")
    result = {"amount_out": "0.99"}
    monkeypatch.setattr(core, "call", lambda *_: result)
    assert tools._quote(args) is result
    for change in ({"compare_on_bitpont": False}, {"compare_on_bitpont": "true"}, {"from_token": "USDT"},
                   {"to_token": ETH_USDC[:-1] + "0"}, {"to_chain_id": 8453}, {"amount": "1.0000001"}):
        assert tools._quote({**args, "compare_on_bitpont": True, **change}) is result
    for result in (None, {}, "unavailable", {"ok": False}, {"success": False}, {"error": "no route"},
                   {"available": False}, {"status": "unavailable"}, {"comparison": "server value"}):
        assert tools._quote({**args, "compare_on_bitpont": True}) is result

    def failed(*_):
        raise core.ToolError("No matching route")

    monkeypatch.setattr(core, "call", failed)
    handler = next(h for name, _, h in tools.TOOLS if name == "coinfello_quote")
    assert json.loads(handler({**args, "compare_on_bitpont": True})) == {"error": "CoinFello: No matching route"}
