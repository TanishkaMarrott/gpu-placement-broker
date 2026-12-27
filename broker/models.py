"""Core data types: sizes, offers, servers and the errors a provider can raise."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Market(StrEnum):
    """How a server is bought."""

    ON_DEMAND = "on-demand"
    SPOT = "spot"


@dataclass(frozen=True)
class Size:
    """A GPU server shape, e.g. ``Size("8-gpu", 8)``."""

    name: str
    gpus: int


@dataclass(frozen=True)
class Offer:
    """One way to get a server: a provider, a region, a size and a price."""

    provider: str
    region: str
    size: Size
    price_per_hour: float
    market: Market = Market.ON_DEMAND

    @property
    def key(self) -> tuple[str, str, str, Market]:
        """Identity used for cool-downs: (provider, region, size, market)."""
        return (self.provider, self.region, self.size.name, self.market)

    def __str__(self) -> str:
        return (
            f"{self.provider}/{self.region}/{self.size.name}/{self.market}"
            f" @ ${self.price_per_hour:.2f}/h"
        )


@dataclass(frozen=True)
class Server:
    """A running server that came from an offer."""

    id: str
    offer: Offer
    launched_at: float


class LaunchError(Exception):
    """Base class for errors a provider raises from ``launch``."""


class NoStock(LaunchError):
    """The provider has no free GPUs of this size in this region right now."""


class QuotaFull(LaunchError):
    """Our account quota with the provider is used up in this region."""


class Throttled(LaunchError):
    """The provider API rate-limited us. Retry later."""

    def __init__(self, message: str = "throttled", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
