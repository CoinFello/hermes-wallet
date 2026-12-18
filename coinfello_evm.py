"""EVM plumbing for the Ledger signer: chains, amounts, transaction encoding, RPC.

The Ledger account is the human's own address, not the CoinFello automation
wallet, so nothing here goes through CoinFello: the plugin builds a plain
EIP-1559 send itself, the Ledger signs it, and the plugin broadcasts it to the
chain's RPC. Only sends (native, or an allowlisted ERC-20 ``transfer``); no
contract calls the device would have to blind-sign.

Amounts are integers in base units from the first parse on. A float never
holds a token amount.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

try:  # package import inside Hermes; plain import in tests
    from .coinfello_core import normalize_amount
except ImportError:  # pragma: no cover
    from coinfello_core import normalize_amount  # type: ignore[no-redef]


@dataclass(frozen=True)
class Chain:
    chain_id: int
    name: str
    native_symbol: str
    default_rpc: str
    explorer: str
    testnet: bool


CHAINS: dict[int, Chain] = {
    c.chain_id: c
    for c in (
        Chain(8453, "Base", "ETH", "https://mainnet.base.org", "https://basescan.org", False),
        Chain(84532, "Base Sepolia", "ETH", "https://sepolia.base.org", "https://sepolia.basescan.org", True),
        Chain(
            11155111,
            "Sepolia",
            "ETH",
            "https://ethereum-sepolia-rpc.publicnode.com",
            "https://sepolia.etherscan.io",
            True,
        ),
    )
}

NATIVE_DECIMALS = 18
#: ``transfer(address,uint256)``
ERC20_TRANSFER_SELECTOR = bytes.fromhex("a9059cbb")
#: ``balanceOf(address)``
ERC20_BALANCE_OF_SELECTOR = bytes.fromhex("70a08231")

_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_RPC_TIMEOUT_SECONDS = 15
#: Public RPCs (Base's among them) answer 403 to urllib's default User-Agent.
_RPC_USER_AGENT = "hermes-coinfello"


def rpc_env_var(chain_id: int) -> str:
    return f"COINFELLO_RPC_URL_{chain_id}"


def rpc_url(chain: Chain) -> str:
    """The chain's RPC: ``COINFELLO_RPC_URL_<chainId>`` when set, else a public endpoint."""
    return os.environ.get(rpc_env_var(chain.chain_id), "").strip() or chain.default_rpc


def chain_for(value: Any) -> Chain:
    """A supported chain by id (``8453``, ``"8453"``) or name (``"base sepolia"``)."""
    text = str(value if value is not None else "").strip().lower()
    for chain in CHAINS.values():
        if text in (str(chain.chain_id), chain.name.lower()):
            return chain
    names = ", ".join(f"{c.name} ({c.chain_id})" for c in CHAINS.values())
    raise ValueError(f"Ledger sends support {names}.")


def parse_address(value: Any) -> str:
    """A 0x address, lower-cased. Refuses anything that is not 20 hex bytes,
    and a mixed-case address whose EIP-55 checksum does not match (a typo)."""
    text = str(value if value is not None else "").strip()
    if not _ADDRESS_RE.fullmatch(text):
        raise ValueError("Enter the recipient as a full 0x address (42 characters).")
    digits = text[2:]
    if digits != digits.lower() and digits != digits.upper() and text != to_checksum_address(text):
        raise ValueError("This address's checksum does not match: check it for a typo, or paste it again.")
    return text.lower()


def to_base_units(amount: Any, decimals: int) -> int:
    """``"1.5"`` with 6 decimals -> ``1500000``. String math only."""
    normalized = normalize_amount(amount)
    whole, _, fraction = normalized.partition(".")
    if len(fraction) > decimals:
        raise ValueError(f"This token has {decimals} decimals; use at most {decimals} digits after the dot.")
    return int(whole) * 10**decimals + int(fraction.ljust(decimals, "0") or "0")


def from_base_units(value: int, decimals: int) -> str:
    """``1500000`` with 6 decimals -> ``"1.5"``."""
    whole, fraction = divmod(value, 10**decimals)
    text = str(fraction).rjust(decimals, "0").rstrip("0") if decimals else ""
    return f"{whole}.{text}" if text else str(whole)


# -- RLP and EIP-1559 ---------------------------------------------------------

RlpItem = bytes | int | list


def _int_bytes(value: int) -> bytes:
    if value < 0:
        raise ValueError("RLP cannot encode a negative integer")
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def _length_prefix(length: int, offset: int) -> bytes:
    if length < 56:
        return bytes([offset + length])
    encoded = _int_bytes(length)
    return bytes([offset + 55 + len(encoded)]) + encoded


def rlp_encode(item: RlpItem) -> bytes:
    if isinstance(item, int):
        item = _int_bytes(item)
    if isinstance(item, bytes):
        if len(item) == 1 and item[0] < 0x80:
            return item
        return _length_prefix(len(item), 0x80) + item
    payload = b"".join(rlp_encode(child) for child in item)
    return _length_prefix(len(payload), 0xC0) + payload


@dataclass(frozen=True)
class Eip1559Tx:
    chain_id: int
    nonce: int
    max_priority_fee_per_gas: int
    max_fee_per_gas: int
    gas: int
    to: str
    value: int
    data: bytes

    def _fields(self) -> list:
        return [
            self.chain_id,
            self.nonce,
            self.max_priority_fee_per_gas,
            self.max_fee_per_gas,
            self.gas,
            bytes.fromhex(self.to[2:]),
            self.value,
            self.data,
            [],  # access list
        ]

    def unsigned(self) -> bytes:
        """The bytes the Ledger signs: ``0x02 || rlp([...])``."""
        return b"\x02" + rlp_encode(self._fields())

    def signed(self, y_parity: int, r: int, s: int) -> bytes:
        """The raw transaction to broadcast."""
        return b"\x02" + rlp_encode(self._fields() + [y_parity, r, s])

    @property
    def max_cost_wei(self) -> int:
        return self.gas * self.max_fee_per_gas


def erc20_transfer_data(to: str, amount: int) -> bytes:
    return ERC20_TRANSFER_SELECTOR + bytes(12) + bytes.fromhex(to[2:]) + amount.to_bytes(32, "big")


# -- JSON-RPC -----------------------------------------------------------------

# -- keccak-256 ---------------------------------------------------------------
#
# Ethereum's keccak-256 (the original Keccak padding, not hashlib's SHA3-256),
# for a send's transaction hash and EIP-55 address checksums. Pure Python: a
# few hashes per send, so speed does not matter, and no new dependency.

_KECCAK_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)
#: Rotation of lane (x, y), indexed x + 5y.
_KECCAK_ROT = (0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43, 25, 39, 41, 45, 15, 21, 8, 18, 2, 61, 56, 14)
_MASK64 = (1 << 64) - 1
_KECCAK_RATE = 136  # bytes, for a 256-bit output


def _rol(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (64 - shift))) & _MASK64 if shift else value


def _keccak_f(a: list[int]) -> None:
    for rc in _KECCAK_RC:
        c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
        for x in range(5):
            d = c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1)
            for y in range(0, 25, 5):
                a[x + y] ^= d
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol(a[x + 5 * y], _KECCAK_ROT[x + 5 * y])
        for y in range(0, 25, 5):
            row = b[y:y + 5]
            for x in range(5):
                a[x + y] = row[x] ^ (~row[(x + 1) % 5] & row[(x + 2) % 5])
        a[0] ^= rc


def _keccak(data: bytes, domain: int) -> bytes:
    """The sponge with a 256-bit output; ``domain`` is the padding's first byte
    (0x01 for Keccak, 0x06 for SHA3-256, which the tests check against hashlib)."""
    padded = bytearray(data) + bytes([domain])
    padded += bytes(-len(padded) % _KECCAK_RATE)
    padded[-1] |= 0x80
    lanes = [0] * 25
    for start in range(0, len(padded), _KECCAK_RATE):
        block = padded[start:start + _KECCAK_RATE]
        for i in range(_KECCAK_RATE // 8):
            lanes[i] ^= int.from_bytes(block[8 * i:8 * i + 8], "little")
        _keccak_f(lanes)
    return b"".join(lane.to_bytes(8, "little") for lane in lanes[:4])


def keccak256(data: bytes) -> bytes:
    return _keccak(data, 0x01)


def transaction_hash(raw: bytes) -> str:
    """The hash a node gives a signed EIP-1559 transaction: keccak-256 of its bytes."""
    return "0x" + keccak256(raw).hex()


def to_checksum_address(address: str) -> str:
    """EIP-55 mixed case for a 0x address."""
    lower = address[2:].lower()
    digest = keccak256(lower.encode("ascii")).hex()
    return "0x" + "".join(c.upper() if int(d, 16) >= 8 else c for c, d in zip(lower, digest))


class RpcError(RuntimeError):
    """The chain's RPC refused a request or could not be reached."""


def _hex(value: int) -> str:
    return hex(value)


class Rpc:
    """Just the JSON-RPC calls a send needs, against one chain."""

    def __init__(self, chain: Chain):
        self.chain = chain
        self.url = rpc_url(chain)

    def call(self, method: str, params: list) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = urllib.request.Request(
            self.url, data=body, headers={"Content-Type": "application/json", "User-Agent": _RPC_USER_AGENT},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=_RPC_TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RpcError(f"{self.chain.name} RPC unreachable ({method}): {exc}") from exc
        if not isinstance(payload, dict):
            raise RpcError(f"{self.chain.name} RPC sent an unreadable answer to {method}.")
        if payload.get("error"):
            error = payload["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise RpcError(f"{self.chain.name} RPC refused {method}: {message}")
        return payload.get("result")

    def _int(self, method: str, params: list) -> int:
        result = self.call(method, params)
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RpcError(f"{self.chain.name} RPC sent an unexpected {method} result.")
        return int(result, 16)

    def nonce(self, address: str) -> int:
        return self._int("eth_getTransactionCount", [address, "pending"])

    def native_balance(self, address: str) -> int:
        return self._int("eth_getBalance", [address, "latest"])

    def token_balance(self, token: str, address: str) -> int:
        data = ERC20_BALANCE_OF_SELECTOR + bytes(12) + bytes.fromhex(address[2:])
        return self._int("eth_call", [{"to": token, "data": "0x" + data.hex()}, "latest"])

    def estimate_gas(self, sender: str, to: str, value: int, data: bytes) -> int:
        return self._int(
            "eth_estimateGas",
            [{"from": sender, "to": to, "value": _hex(value), "data": "0x" + data.hex()}],
        )

    def fees(self) -> tuple[int, int]:
        """(max priority fee, max fee): the tip the node suggests, on top of
        twice the latest base fee so the send survives a few rising blocks."""
        block = self.call("eth_getBlockByNumber", ["latest", False])
        base_fee = block.get("baseFeePerGas") if isinstance(block, dict) else None
        if not isinstance(base_fee, str):
            raise RpcError(f"{self.chain.name} RPC sent no base fee; is it an EIP-1559 chain?")
        priority = self._int("eth_maxPriorityFeePerGas", [])
        return priority, 2 * int(base_fee, 16) + priority

    def send_raw(self, raw: bytes) -> str:
        result = self.call("eth_sendRawTransaction", ["0x" + raw.hex()])
        if not isinstance(result, str):
            raise RpcError(f"{self.chain.name} RPC accepted the transaction but sent no hash.")
        return result


def explorer_tx_url(chain: Chain, tx_hash: str) -> str:
    return f"{chain.explorer}/tx/{tx_hash}"
