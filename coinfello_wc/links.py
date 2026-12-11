"""Phone-wallet deep links and the pairing QR for a WalletConnect ``wc:`` URI.

The vendored library has no deep-link helper, so the links are built here
from each wallet's published WalletConnect link (``<base>wc?uri=<encoded>``,
the form the WalletConnect explorer lists). They only help when the link is
opened ON the phone (the agent's reply in a phone chat app, or a link the
human sends themselves); in the desktop pane the QR is the main path.
"""

from __future__ import annotations

from urllib.parse import quote

#: (id, display name, link base). Order is the order the pane shows them.
WALLET_LINKS: tuple[tuple[str, str, str], ...] = (
    ("metamask", "MetaMask", "https://metamask.app.link/wc?uri="),
    ("rainbow", "Rainbow", "https://rnbwapp.com/wc?uri="),
    ("trust", "Trust Wallet", "https://link.trustwallet.com/wc?uri="),
    ("coinbase", "Coinbase Wallet", "https://go.cb-w.com/wc?uri="),
    ("rabby", "Rabby", "rabby://wc?uri="),
    ("zerion", "Zerion", "https://app.zerion.io/wc?uri="),
)


def deep_links(uri: str) -> list[dict]:
    """``[{id, name, url}]``: open the pairing in that wallet app on a phone."""
    if not isinstance(uri, str) or not uri.startswith("wc:"):
        return []
    encoded = quote(uri, safe="")
    return [{"id": wid, "name": name, "url": base + encoded} for wid, name, base in WALLET_LINKS]


def qr_svg_data_uri(uri: str) -> str | None:
    """The pairing QR as a STANDALONE SVG data URI (an ``<img>`` refuses a
    namespace-less inline SVG), dark on light; None without segno.

    ``make_qr`` never emits a Micro QR, which phone scanners cannot read.
    """
    try:
        import segno
    except ImportError:
        return None
    return segno.make_qr(uri, error="l", boost_error=True).svg_data_uri(
        scale=4, border=2, dark="#000000", light="#ffffff"
    )
