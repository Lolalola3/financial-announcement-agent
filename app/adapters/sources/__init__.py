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
from app.adapters.sources.sse import SSE_SOURCE_CONTRACT, SseAdapter, SseDiscoveryResult, SseQuery
from app.adapters.sources.szse import (
    SZSE_SOURCE_CONTRACT,
    SzseAdapter,
    SzseDiscoveryResult,
    SzseQuery,
)

__all__ = [
    "CNINFO_SOURCE_CONTRACT",
    "SSE_SOURCE_CONTRACT",
    "SZSE_SOURCE_CONTRACT",
    "CninfoAdapter",
    "CninfoQuery",
    "DiscoveryResult",
    "SourceAnnouncement",
    "SseAdapter",
    "SseDiscoveryResult",
    "SseQuery",
    "SzseAdapter",
    "SzseDiscoveryResult",
    "SzseQuery",
]
