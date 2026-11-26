"""A small, thread-safe, locally controllable clock.

The service never calls ``time.time()`` directly.  Every deadline decision is
made from ``Clock.now()`` so tests (and the demo) can pin or advance time.

Three modes are supported:

* ``real``    -- wall clock (default).
* ``fixed``   -- a frozen instant, advanced explicitly with ``advance()``.
* ``offset``  -- wall clock plus an explicit offset.

The mode is process-local.  This is intentional: the exercise asks for a
locally controllable clock, not a distributed one.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone


def iso(epoch: float | None) -> str | None:
    """Render an epoch second value as an ISO-8601 UTC string."""
    if epoch is None:
        return None
    dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_epoch(value: str | float | int) -> float:
    """Parse an ISO-8601 datetime or a numeric epoch value into epoch seconds.

    Naive datetimes are interpreted as UTC so comparisons never depend on the
    host timezone.
    """
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class Clock:
    def __init__(self, mode: str = "real", now: float | None = None) -> None:
        if mode not in {"real", "fixed", "offset"}:
            raise ValueError("clock mode must be real, fixed or offset")
        self._lock = threading.Lock()
        self._mode = mode
        self._fixed = float(now) if now is not None else time.time()
        self._offset = 0.0

    def now(self) -> float:
        with self._lock:
            return self._now_unlocked()

    def _now_unlocked(self) -> float:
        if self._mode == "fixed":
            return self._fixed
        # ``real`` and ``offset`` both follow the wall clock; ``offset`` mode
        # simply starts with a user-provided shift, and ``advance`` keeps
        # accumulating the shift in either mode.
        return time.time() + self._offset

    def describe(self) -> dict:
        with self._lock:
            now = self._now_unlocked()
            return {
                "mode": self._mode,
                "now": iso(now),
                "now_epoch": now,
                "fixed_now": iso(self._fixed) if self._mode == "fixed" else None,
                "offset_seconds": self._offset,
            }

    def set_fixed(self, now: float) -> None:
        with self._lock:
            self._mode = "fixed"
            self._fixed = float(now)
            self._offset = 0.0

    def set_offset(self, seconds: float) -> None:
        with self._lock:
            self._mode = "offset"
            self._offset = float(seconds)

    def set_real(self) -> None:
        with self._lock:
            self._mode = "real"
            self._offset = 0.0

    def advance(self, seconds: float) -> float:
        """Advance whichever simulated time is active and return the new now."""
        with self._lock:
            if self._mode == "fixed":
                self._fixed += float(seconds)
            else:
                self._offset += float(seconds)
            if self._mode == "fixed":
                return self._fixed
            return time.time() + self._offset
