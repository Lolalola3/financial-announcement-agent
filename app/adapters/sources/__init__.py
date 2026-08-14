"""Public-disclosure source adapters.

The CNINFO contract in this package is a frozen, synthetic candidate contract.  It
has deliberately not been promoted to a LIVE-verified source contract.
"""

from app.adapters.sources.cninfo import (
    CNINFO_SOURCE_CONTRACT,
    CninfoAdapter,
    CninfoQuery,
    DiscoveryResult,
    SourceAnnouncement,
)

__all__ = [
    "CNINFO_SOURCE_CONTRACT",
    "CninfoAdapter",
    "CninfoQuery",
    "DiscoveryResult",
    "SourceAnnouncement",
]
