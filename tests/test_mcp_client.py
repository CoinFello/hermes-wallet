"""Tests for the stdlib MCP streamable-HTTP client."""

from __future__ import annotations

from conftest import bearer_transport
import pytest

import coinfello_mcp
from coinfello_mcp import CoinFelloMCP, MCPError, ToolError


def _url(server) -> str:
    host, port = server.server_address[:2]
    return f"http://{host}:{port}/mcp"


def test_initialize_and_call_tool(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    server_info = client.initialize()
    assert server_info["serverInfo"]["name"] == "coinfello"
    assert mock_mcp.mock_state["initialized_notices"] == 1

    result = client.call_tool("whoami", {})
    assert result["wallet_address"] == "0xWALLET"
    # exactly one initialize so far
    assert mock_mcp.mock_state["initialize_calls"] == 1


def test_lazy_initialization_and_sse_response(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    mock_mcp.mock_state["sse_mode"] = True

    # no explicit initialize: call_tool must initialize lazily and parse the
    # SSE-encoded response
    result = client.call_tool("get_balances", {})
    assert result["totalValueUsd"] == 2500.0
    assert [token["symbol"] for token in result["tokens"]] == ["USDC", "ETH"]


def test_tool_error_raises_with_server_text(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    with pytest.raises(ToolError) as excinfo:
        client.call_tool("boom")
    assert "boom failed" in str(excinfo.value)


def test_text_result_returned_verbatim(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    result = client.call_tool("privy_send_login_code", {"email": "a@b.c"})
    assert "login code was sent" in result


def test_session_expiry_reinitializes_and_retries(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    client.initialize()

    # invalidates the server-side session; the next call 404s, and the client
    # must re-initialize and succeed without surfacing the error
    client.call_tool("expire_session")
    result = client.call_tool("whoami", {})
    assert result["wallet_address"] == "0xWALLET"
    assert mock_mcp.mock_state["initialize_calls"] == 2


def test_retry_disabled_surfaces_session_expiry(mock_mcp):
    client = CoinFelloMCP(_url(mock_mcp))
    client.initialize()
    client.call_tool("expire_session")
    with pytest.raises(coinfello_mcp.SessionExpired):
        client.call_tool("whoami", {}, _retry=False)


def test_unreachable_server_raises_mcp_error():
    client = CoinFelloMCP("http://127.0.0.1:1/mcp", timeout=2.0)
    with pytest.raises(MCPError):
        client.call_tool("whoami", {})

def _redirect_server(status, location):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_does_not_follow_a_redirect_to_another_host(mock_mcp):
    # CoinFello moved /api/mcp/mcp -> /api/mcp with a 308.
    host, port = mock_mcp.server_address[:2]
    old = _redirect_server(308, f"http://{host}:{port}/mcp")
    try:
        client = CoinFelloMCP(f"http://127.0.0.1:{old.server_address[1]}/api/mcp/mcp")
        # Different port = different host: must NOT follow (token stays home).
        with pytest.raises(MCPError):
            client.initialize()
    finally:
        old.shutdown()


def test_same_host_redirect_is_followed(mock_mcp):
    host, port = mock_mcp.server_address[:2]
    client = CoinFelloMCP(f"http://{host}:{port}/old-path")
    assert client._same_host_redirect(308, {"Location": "/mcp"}) == f"http://{host}:{port}/mcp"
    assert client._same_host_redirect(308, {"location": "https://evil.example/mcp"}) is None
    assert client._same_host_redirect(302, {"Location": "/mcp"}) is None


def test_a_401_means_the_sign_in_is_gone(mock_mcp):
    def unauthorized(url, payload, headers, timeout):
        return 401, {}, b""

    client = CoinFelloMCP("https://app.coinfello.com/api/mcp", transport=unauthorized)
    with pytest.raises(coinfello_mcp.SignInRequired):
        client.initialize()


def test_a_401_carries_the_server_reason(mock_mcp):
    """A sign-in Hermes holds but CoinFello refuses is a rejection, not "not
    signed in yet", and keeps the server's own reason."""

    def rejected(url, payload, headers, timeout):
        return 401, {}, b'{"error":"invalid_token","error_description":"Invalid token"}'

    client = CoinFelloMCP("https://app.coinfello.com/api/mcp", transport=rejected)
    with pytest.raises(coinfello_mcp.SignInRejected) as excinfo:
        client.initialize()
    assert excinfo.value.reason == "Invalid token"
    assert "Invalid token" in str(excinfo.value)


def test_a_401_without_a_body_is_still_a_rejection():
    client = CoinFelloMCP(
        "https://app.coinfello.com/api/mcp", transport=lambda *a: (401, {}, b"<html>")
    )
    with pytest.raises(coinfello_mcp.SignInRejected) as excinfo:
        client.initialize()
    assert excinfo.value.reason == ""


def test_requests_carry_no_credential_of_their_own():
    """Hermes attaches the bearer; the plugin's own headers never hold one."""
    seen = {}

    def capture(url, payload, headers, timeout):
        seen.update(headers)
        return 200, {}, b'{"jsonrpc":"2.0","id":1,"result":{}}'

    CoinFelloMCP("https://app.coinfello.com/api/mcp", transport=capture)._post({"jsonrpc": "2.0"})
    assert not any(key.lower() == "authorization" for key in seen)


def test_requests_name_the_plugin_and_its_manifest_version(mock_mcp):
    """The User-Agent is the only client metadata CoinFello's activity
    analytics read; it must match the version actually installed."""
    import re
    from pathlib import Path

    import coinfello_mcp

    manifest = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text()
    version = re.search(r"^version:\s*(\S+)", manifest, re.M).group(1).strip("\"'")
    assert coinfello_mcp.CLIENT_INFO["version"] == version
    assert coinfello_mcp.USER_AGENT.startswith(f"coinfello-hermes-plugin/{version} ")

    host, port = mock_mcp.server_address[:2]
    client = coinfello_mcp.CoinFelloMCP(f"http://{host}:{port}/mcp", transport=bearer_transport("tok-live"))
    client.list_tools()
    assert mock_mcp.mock_state["user_agents"][-1] == coinfello_mcp.USER_AGENT
