"""Extra free space added on top of a staged MiSTer pack.

``misterSaveBufferMiB`` (default 64) is the historical knob. When it is
larger than dosforge's built-in growth allowance, only the difference is
added, because that allowance is already inside ``requiredFree``.

``misterSaveBufferPercent`` is optional. When it is set, that percent of
the staged game bytes is added as well. Leaving it unset keeps the 64 MiB
behavior used by existing Linux recipes.
"""

from __future__ import annotations


def extra_save_bytes(
    staged_bytes: int,
    buffer_mib,
    buffer_percent,
    builtin_growth: int,
) -> int:
    try:
        buffer_bytes = int(buffer_mib) * 1024 * 1024
    except (TypeError, ValueError):
        buffer_bytes = 64 * 1024 * 1024

    extra = 0
    if buffer_bytes > builtin_growth:
        extra += buffer_bytes - builtin_growth

    if buffer_percent not in (None, ""):
        try:
            percent = float(buffer_percent)
        except (TypeError, ValueError):
            percent = 0
        if percent > 0:
            extra += int(int(staged_bytes) * percent / 100.0)
    return extra
