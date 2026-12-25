"""Container memory measurement for the soft-limit guard."""

from __future__ import annotations

import ctypes
import gc
import os
import resource
from pathlib import Path

_CGROUP_V2_USAGE = Path("/sys/fs/cgroup/memory.current")
_CGROUP_V1_USAGE = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
_CGROUP_V2_LIMIT = Path("/sys/fs/cgroup/memory.max")
_CGROUP_V1_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
_MAX_REASONABLE_BYTES = 1 << 60


def read_memory_usage_mb() -> float:
    """Return cgroup memory usage in MiB, falling back to process max RSS."""
    for path in (_CGROUP_V2_USAGE, _CGROUP_V1_USAGE):
        try:
            raw = path.read_text(encoding="ascii").strip()
            if raw and raw != "max":
                value = int(raw)
                if value >= 0:
                    return value / (1024 * 1024)
        except (OSError, ValueError):
            continue
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB, macOS bytes.
    return usage / 1024.0 if os.name != "darwin" else usage / (1024 * 1024)


def read_memory_limit_mb() -> int | None:
    for path in (_CGROUP_V2_LIMIT, _CGROUP_V1_LIMIT):
        try:
            raw = path.read_text(encoding="ascii").strip()
            if not raw or raw == "max":
                continue
            value = int(raw)
            if 0 < value < _MAX_REASONABLE_BYTES:
                return max(1, value // (1024 * 1024))
        except (OSError, ValueError):
            continue
    return None


def release_freed_memory() -> None:
    """Run GC and ask glibc to return free arenas to the OS (best effort)."""
    gc.collect()
    if os.name != "posix":
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except (OSError, AttributeError):
        pass


__all__ = [
    "read_memory_limit_mb",
    "read_memory_usage_mb",
    "release_freed_memory",
]
