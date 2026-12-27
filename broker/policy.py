"""Placement policies: which offers are allowed and in what order to try them."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum

from broker.models import Market, Offer


class Order(StrEnum):
    CHEAPEST = "cheapest"
    """Lowest price first; preferred-provider order breaks ties."""
    PREFERRED = "preferred"
    """Preferred-provider order first; price breaks ties within a provider."""


@dataclass(frozen=True)
class Policy:
    """Rules for choosing among offers.

    Attributes:
        name: Label shown in traces and reports.
        order: How allowed offers are sorted.
        preferred_providers: Provider names, most preferred first. Unlisted
            providers come after listed ones.
        allowed_providers: If set, only these providers are used.
        allowed_regions: If set, only these regions are used (data residency).
        allow_spot: If False, only on-demand offers are used.
        max_price_per_hour: If set, dearer offers are skipped.
    """

    name: str = "default"
    order: Order = Order.CHEAPEST
    preferred_providers: tuple[str, ...] = ()
    allowed_providers: frozenset[str] | None = None
    allowed_regions: frozenset[str] | None = None
    allow_spot: bool = True
    max_price_per_hour: float | None = None
    _rank: dict[str, int] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        rank = {p: i for i, p in enumerate(self.preferred_providers)}
        object.__setattr__(self, "_rank", rank)

    def on_demand_only(self) -> Policy:
        """The same policy with spot turned off (used after a spot reclaim)."""
        return replace(self, name=f"{self.name}+on-demand", allow_spot=False)

    def reject_reason(self, offer: Offer) -> str | None:
        """Why this policy rules the offer out, or None if it is allowed."""
        if self.allowed_providers is not None and offer.provider not in self.allowed_providers:
            return f"provider {offer.provider} not in allowed providers"
        if self.allowed_regions is not None and offer.region not in self.allowed_regions:
            return f"region {offer.region} not in data-residency allow-list"
        if not self.allow_spot and offer.market is Market.SPOT:
            return "spot not allowed by policy"
        if self.max_price_per_hour is not None and offer.price_per_hour > self.max_price_per_hour:
            return f"price ${offer.price_per_hour:.2f}/h above cap ${self.max_price_per_hour:.2f}/h"
        return None

    def sort_key(self, offer: Offer) -> tuple[object, ...]:
        """Sort key for allowed offers. Ends with stable fields so order is deterministic."""
        rank = self._rank.get(offer.provider, len(self._rank))
        tail = (offer.provider, offer.region, offer.market.value)
        if self.order is Order.PREFERRED:
            return (rank, offer.price_per_hour, *tail)
        return (offer.price_per_hour, rank, *tail)

    def rank(self, offers: list[Offer]) -> tuple[list[Offer], list[tuple[Offer, str]]]:
        """Split offers into (allowed in try order, [(rejected, reason)])."""
        allowed: list[Offer] = []
        rejected: list[tuple[Offer, str]] = []
        for offer in offers:
            reason = self.reject_reason(offer)
            if reason is None:
                allowed.append(offer)
            else:
                rejected.append((offer, reason))
        allowed.sort(key=self.sort_key)
        return allowed, rejected
