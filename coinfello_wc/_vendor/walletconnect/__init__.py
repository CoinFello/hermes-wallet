"""
WalletConnect v2 (Reown) client implementation in Python.

NOTE: The protocol implementation is still in progress. See the README for project status.
"""

from .constants import DEFAULT_RELAY_URL
from .exceptions import MissingProjectIdError, SdkError, WalletConnectError
from .pairing import PairingURI
from .sign.state import ClientState, Session
from .types import Metadata, ProposalNamespace, SessionNamespace
from .utils.caip import AccountId, ChainId

# Vendored copy (see ../NOTICE): the version is the upstream commit it was taken from.
from .version import __version__

__all__ = [
    "DEFAULT_RELAY_URL",
    "AccountId",
    "ChainId",
    "ClientState",
    "Metadata",
    "MissingProjectIdError",
    "PairingURI",
    "ProposalNamespace",
    "SdkError",
    "Session",
    "SessionNamespace",
    "WalletConnectError",
    "__version__",
]
