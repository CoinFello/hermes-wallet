"""plugin.yaml and pyproject.toml: what Hermes reads before it loads the plugin.

The contract under test:
  - the manifest asks for exactly one host capability, ``conversation.cards``
    (ctx.post_card), which Hermes grants at an interactive consent;
  - the plugin still loads on Hermes 0.23.0: without the capability or the
    API, cards stay in the pane;
  - both files and the plugin's MCP client info carry the same version, from
    the release that added card posting;
  - the sign-in block is unchanged.
"""

from __future__ import annotations

import re
from pathlib import Path

import coinfello_mcp

ROOT = Path(__file__).resolve().parent.parent

#: The sign-in block decides where Hermes sends the CoinFello grant, so a
#: change to it must be deliberate: update this copy in the same change.
OAUTH_BLOCK = """\
oauth:
  - id: coinfello
    authorize_url: https://app.coinfello.com/api/auth/mcp/authorize
    token_url: https://app.coinfello.com/api/auth/mcp/token
    scopes:
      - offline_access
    client_id_env: COINFELLO_OAUTH_CLIENT_ID
    hosts:
      - app.coinfello.com
"""


def _manifest() -> str:
    return (ROOT / "plugin.yaml").read_text()


def _block(text: str, key: str) -> str:
    """The top-level ``key:`` entry, up to the next top-level line."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{key}:"))
    end = next((i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith(" ")), len(lines))
    return "\n".join(lines[start:end]) + "\n"


def _scalar(text: str, key: str) -> str:
    return re.search(rf"^{key}:\s*(.+)$", text, re.M).group(1).strip().strip("\"'")


def _items(block: str) -> list[str]:
    head, _, rest = block.partition("\n")
    inline = head.split(":", 1)[1].strip()
    if inline:
        return [item.strip() for item in inline.strip("[]").split(",") if item.strip()]
    return [line.strip()[2:].strip() for line in rest.splitlines() if line.strip().startswith("- ")]


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def test_the_manifest_declares_card_posting():
    manifest = _manifest()
    assert _items(_block(manifest, "capabilities")) == ["conversation.cards"]
    assert _scalar(manifest, "requires_hermes") == ">=0.23.0"

    version = _scalar(manifest, "version")
    pyproject = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
    assert pyproject == version
    # The server sees this one in clientInfo and the User-Agent.
    assert coinfello_mcp.CLIENT_INFO["version"] == version
    assert _version(version) >= (0, 5, 0)

    assert _block(manifest, "oauth") == OAUTH_BLOCK
