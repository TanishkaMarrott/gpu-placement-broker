"""The interface every provider (real or fake) implements, plus a clock interface."""

from __future__ import annotations

import time
from typing import Protocol

from broker.models import Offer, Server, Size


class Provider(Protocol):
    """A source of GPU servers.

    ``launch`` may raise :class:`~broker.models.NoStock`,
    :class:`~broker.models.QuotaFull` or :class:`~broker.models.Throttled`.
    """

    @property
    def name(self) -> str: ...

    def offers(self, size: Size) -> list[Offer]:
        """Every region and market where this size can be bought, with prices."""
        ...

    def launch(self, offer: Offer) -> Server:
        """Start a server for ``offer`` or raise a LaunchError."""
        ...

    def terminate(self, server: Server) -> None:
        """Stop a server this provider launched."""
        ...


class Clock(Protocol):
    """Time source. Injected so tests and the simulator can use virtual time."""

    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Wall-clock time."""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class VirtualClock:
    """A clock that only moves when told to. ``sleep`` advances it instantly."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += max(0.0, seconds)

    def advance_to(self, t: float) -> None:
        """Move forward to ``t``. Never moves backwards."""
        self._now = max(self._now, t)
