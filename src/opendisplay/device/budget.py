"""How long a store upload may need its session, used for renewal and admission alike."""

from __future__ import annotations

import math

from .named_store import NAMED_STORE_ACK_TIMEOUT, NAMED_STORE_COMMIT_TIMEOUT
from .slots import raw_erase_timeout
from .upload import Uploader

# Planning rate for one DATA write and its ACK; the 90 s ACK timeout is a worst case, not a rate.
# The firmware's hardware log has 7,600 B sent this way in 3.6 s, about 0.1 s per chunk, which also
# matches two 45 ms connection intervals. Doubled for proxies and retransmissions.
_DATA_CHUNK_SECONDS = 0.2


def upload_seconds(payload_bytes: int, chunk_size: int, start_timeout: float, *, later_erase_bytes: int = 0) -> float:
    """Estimate, on the safe side, the seconds from START to the verified commit.

    ``payload_bytes`` is what goes on the wire, after any compression. ``later_erase_bytes`` is the
    raw flash that the firmware erases during DATA and END rather than during START.
    """
    return (
        start_timeout
        + math.ceil(payload_bytes / chunk_size) * _DATA_CHUNK_SECONDS
        # One DATA stall, or every later erase if that is longer.
        + max(NAMED_STORE_ACK_TIMEOUT, raw_erase_timeout(later_erase_bytes, 4096))
        + NAMED_STORE_ACK_TIMEOUT
        + NAMED_STORE_COMMIT_TIMEOUT
        + Uploader.TIMEOUT_ACK
    )
