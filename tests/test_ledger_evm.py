"""The Ledger send's encoding: RLP, EIP-1559 bytes, ERC-20 calldata, amounts.

The transaction vectors were produced by eth-account (an independent
implementation) signing with a throwaway key, so the bytes the Ledger signs
and the raw transaction the plugin broadcasts match what the rest of the
ecosystem builds.
"""

from __future__ import annotations

import pytest

import coinfello_evm as evm

NATIVE = dict(
    tx=evm.Eip1559Tx(
        chain_id=11155111,
        nonce=0,
        max_priority_fee_per_gas=1_000_000_000,
        max_fee_per_gas=30_000_000_000,
        gas=21000,
        to="0x000000000000000000000000000000000000dead",
        value=10**15,
        data=b"",
    ),
    unsigned="02f283aa36a780843b9aca008506fc23ac0082520894000000000000000000000000000000000000dead87038d7ea4c6800080c0",
    v=1,
    r=106827906717230394829315215815187225796634139659469617600841524881021295000323,
    s=46370174677434495944889254934470625874012267951546791369634923975218541689296,
    raw=(
        "02f87583aa36a780843b9aca008506fc23ac0082520894000000000000000000000000000000000000dead87038d7ea4c6800080c001"
        "a0ec2e73d69b2b6336159d227b729e6d57ebdbde56757eaefc37481cd38725fb03"
        "a0668496bb384b76ae711d18f427e364c4eb29d5c17cf17519eb63343853b8f9d0"
    ),
)

ERC20 = dict(
    tx=evm.Eip1559Tx(
        chain_id=8453,
        nonce=300,
        max_priority_fee_per_gas=1_000_000,
        max_fee_per_gas=12_345_678,
        gas=65000,
        to="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        value=0,
        data=evm.erc20_transfer_data("0x" + "11" * 20, 1_000_000),
    ),
    unsigned=(
        "02f86e82210582012c830f424083bc614e82fde894833589fcd6edb6e08f4c7c32d4f71b54bda0291380b844a9059cbb"
        "0000000000000000000000001111111111111111111111111111111111111111"
        "00000000000000000000000000000000000000000000000000000000000f4240c0"
    ),
    v=1,
    r=91049589232346517018566943676764685913815390108262375741865539443337405789336,
    s=44936604348206937514703243552646296959333714948578697633239509208758407531540,
    raw=(
        "02f8b182210582012c830f424083bc614e82fde894833589fcd6edb6e08f4c7c32d4f71b54bda0291380b844a9059cbb"
        "0000000000000000000000001111111111111111111111111111111111111111"
        "00000000000000000000000000000000000000000000000000000000000f4240c001"
        "a0c94c3dc3fb5927aac46308aba5cccd2e0ea0b0c7c79061e15e01c48cbb89f498"
        "a06359377c64cda663a98672a822a5a3a99c01a30415c4c0cccf0d11cfe2620c14"
    ),
)


@pytest.mark.parametrize("case", [NATIVE, ERC20], ids=["native", "erc20"])
def test_unsigned_bytes_match_eth_account(case):
    assert case["tx"].unsigned().hex() == case["unsigned"]


@pytest.mark.parametrize("case", [NATIVE, ERC20], ids=["native", "erc20"])
def test_signed_raw_matches_eth_account(case):
    assert case["tx"].signed(case["v"], case["r"], case["s"]).hex() == case["raw"]


@pytest.mark.parametrize(
    "item, encoded",
    [
        (b"", "80"),
        (0, "80"),
        (b"\x7f", "7f"),
        (b"\x80", "8180"),
        (1024, "820400"),
        ([], "c0"),
        (b"a" * 56, "b838" + "61" * 56),
        ([b"cat", b"dog"], "c88363617483646f67"),
    ],
)
def test_rlp_known_encodings(item, encoded):
    assert evm.rlp_encode(item).hex() == encoded


def test_rlp_refuses_negative():
    with pytest.raises(ValueError):
        evm.rlp_encode(-1)


@pytest.mark.parametrize(
    "amount, decimals, base",
    [
        ("1", 6, 1_000_000),
        (".5", 6, 500_000),
        ("0.000001", 6, 1),
        ("0.001", 18, 10**15),
        ("123456789.123456789012345678", 18, 123456789123456789012345678),
    ],
)
def test_to_base_units(amount, decimals, base):
    assert evm.to_base_units(amount, decimals) == base
    assert evm.to_base_units(evm.from_base_units(base, decimals), decimals) == base


@pytest.mark.parametrize("amount", ["0.0000001", "-1", "1e6", "abc", "0"])
def test_to_base_units_refuses(amount):
    with pytest.raises(ValueError):
        evm.to_base_units(amount, 6)


def test_parse_address():
    assert evm.parse_address(" 0x000000000000000000000000000000000000dEaD ") == "0x" + "0" * 36 + "dead"
    for bad in ("0x123", "dead" * 10, "", None, "0x" + "g" * 40):
        with pytest.raises(ValueError):
            evm.parse_address(bad)


def test_parse_address_checks_a_mixed_case_checksum():
    # EIP-55's own examples.
    for good in (
        "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
        "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
        "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB",
        "0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb",
    ):
        assert evm.to_checksum_address(good.lower()) == good
        assert evm.parse_address(good) == good.lower()
    # All one case carries no checksum, so it is taken as typed.
    assert evm.parse_address("0x5AAEB6053F3E94C9B9A09F33669435E7EF1BEAED") == "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"
    with pytest.raises(ValueError, match="checksum"):
        evm.parse_address("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD")  # last letter's case flipped
    with pytest.raises(ValueError, match="checksum"):
        evm.parse_address("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAee")  # last digit mistyped


@pytest.mark.parametrize("data, expected", [
    (b"", "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"),
    (b"abc", "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"),
    (b"transfer(address,uint256)", "a9059cbb2ab09eb219583f4a59a5d0623ade346d962bcd4e46b11da047c9049b"),
    (b"Transfer(address,address,uint256)", "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"),
])
def test_keccak256_known_answers(data, expected):
    assert evm.keccak256(data).hex() == expected


@pytest.mark.parametrize("length", [0, 1, 135, 136, 137, 271, 272, 500])
def test_keccak_sponge_matches_hashlib_sha3(length):
    # SHA3-256 is the same sponge with another padding byte, so hashlib checks
    # the permutation and the block handling, across block boundaries too.
    import hashlib
    data = bytes(range(256)) * 2
    assert evm._keccak(data[:length], 0x06) == hashlib.sha3_256(data[:length]).digest()


def test_transaction_hash_is_keccak_of_the_raw_bytes():
    raw = bytes.fromhex(NATIVE["raw"])
    assert evm.transaction_hash(raw) == "0x" + evm.keccak256(raw).hex()


def test_chain_for_by_id_or_name():
    assert evm.chain_for(8453).name == "Base"
    assert evm.chain_for("base sepolia").chain_id == 84532
    assert evm.chain_for("11155111").name == "Sepolia"
    with pytest.raises(ValueError, match="Ledger sends support"):
        evm.chain_for("polygon")


def test_rpc_url_env_override(monkeypatch):
    base = evm.CHAINS[8453]
    monkeypatch.delenv("COINFELLO_RPC_URL_8453", raising=False)
    assert evm.rpc_url(base) == base.default_rpc
    monkeypatch.setenv("COINFELLO_RPC_URL_8453", "https://rpc.example.test")
    assert evm.rpc_url(base) == "https://rpc.example.test"
