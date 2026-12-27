"""Fake providers whose GPU stock drains and refills at random (seeded).

Each region has a fixed number of GPUs shared by us and by "other tenants".
Other tenants' demand follows a mean-reverting random walk, so free stock rises
and falls. When their demand outgrows the free stock, the provider sometimes
(``reclaim_p``) reclaims our spot servers in that region, newest first;
otherwise the other tenants wait.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from broker import Market, NoStock, Offer, QuotaFull, Server, Size, Throttled
from broker.provider import Clock


@dataclass(frozen=True)
class RegionSpec:
    capacity: int
    """Total GPUs in the region."""
    quota: int
    """Most GPUs our account may hold here."""
    price_per_gpu_hour: float
    """On-demand price per GPU-hour (illustrative)."""
    load: float = 0.85
    """Share of capacity other tenants use on average."""


@dataclass(frozen=True)
class Latency:
    """Seconds an API call takes, by result."""

    ok: float = 20.0
    no_stock: float = 6.0
    quota_full: float = 2.0
    throttled: float = 1.0


class FakeProvider:
    """An in-memory provider driven by two seeded RNGs.

    ``world_rng`` drives other tenants' demand (same draws whatever the broker
    does, so every policy sees the same market). ``api_rng`` drives throttling.
    """

    def __init__(
        self,
        name: str,
        regions: dict[str, RegionSpec],
        *,
        clock: Clock,
        seed: int,
        spot_discount: float | None = None,
        throttle_p: float = 0.0,
        latency: Latency | None = None,
        volatility: float = 0.03,
        reclaim_p: float = 0.05,
    ) -> None:
        self._name = name
        self.regions = regions
        self.clock = clock
        self.spot_discount = spot_discount
        self.throttle_p = throttle_p
        self.latency = latency or Latency()
        self.volatility = volatility
        self.reclaim_p = reclaim_p
        self.world_rng = random.Random(f"{seed}:{name}:world")
        self.api_rng = random.Random(f"{seed}:{name}:api")
        self.others = {r: round(s.capacity * s.load) for r, s in regions.items()}
        self.ours = dict.fromkeys(regions, 0)
        self.servers: dict[str, Server] = {}
        self._next_id = 0

    @property
    def name(self) -> str:
        return self._name

    def free(self, region: str) -> int:
        return self.regions[region].capacity - self.others[region] - self.ours[region]

    # ---- Provider protocol ---------------------------------------------

    def offers(self, size: Size) -> list[Offer]:
        out: list[Offer] = []
        for region, spec in self.regions.items():
            price = round(spec.price_per_gpu_hour * size.gpus, 2)
            out.append(Offer(self.name, region, size, price, Market.ON_DEMAND))
            if self.spot_discount is not None:
                spot = round(price * self.spot_discount, 2)
                out.append(Offer(self.name, region, size, spot, Market.SPOT))
        return out

    def launch(self, offer: Offer) -> Server:
        region, gpus = offer.region, offer.size.gpus
        if self.api_rng.random() < self.throttle_p:
            self.clock.sleep(self.latency.throttled)
            raise Throttled("rate limited")
        if self.ours[region] + gpus > self.regions[region].quota:
            self.clock.sleep(self.latency.quota_full)
            raise QuotaFull(f"quota {self.regions[region].quota} GPUs")
        if self.free(region) < gpus:
            self.clock.sleep(self.latency.no_stock)
            raise NoStock(f"{self.free(region)} GPUs free")
        self.clock.sleep(self.latency.ok)
        self.ours[region] += gpus
        self._next_id += 1
        server = Server(f"{self.name}-{self._next_id}", offer, self.clock.now())
        self.servers[server.id] = server
        return server

    def terminate(self, server: Server) -> None:
        if self.servers.pop(server.id, None) is not None:
            self.ours[server.offer.region] -= server.offer.size.gpus

    # ---- simulation hooks ----------------------------------------------

    def tick(self) -> list[Server]:
        """Move other tenants' demand one step. Returns our spot servers reclaimed."""
        reclaimed: list[Server] = []
        for region, spec in self.regions.items():
            target = spec.capacity * spec.load
            drift = 0.2 * (target - self.others[region])
            noise = self.world_rng.gauss(0.0, spec.capacity * self.volatility)
            reclaim_roll = self.world_rng.random()  # drawn every tick to keep streams aligned
            wanted = max(0, min(spec.capacity, round(self.others[region] + drift + noise)))
            shortfall = wanted - (spec.capacity - self.ours[region])
            if shortfall > 0 and reclaim_roll < self.reclaim_p:
                reclaimed += self._reclaim_spot(region, shortfall)
            self.others[region] = min(wanted, spec.capacity - self.ours[region])
        return reclaimed

    def _reclaim_spot(self, region: str, gpus_needed: int) -> list[Server]:
        victims = [
            s
            for s in self.servers.values()
            if s.offer.region == region and s.offer.market is Market.SPOT
        ]
        victims.sort(key=lambda s: s.launched_at, reverse=True)  # newest first
        taken: list[Server] = []
        for server in victims:
            if gpus_needed <= 0:
                break
            self.terminate(server)
            gpus_needed -= server.offer.size.gpus
            taken.append(server)
        return taken
