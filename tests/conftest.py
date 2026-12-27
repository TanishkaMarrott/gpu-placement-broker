"""Shared test helpers: a scripted provider whose launch results are set per offer."""

from __future__ import annotations

from collections import defaultdict, deque

import pytest

from broker import LaunchError, Market, Offer, Server, Size, VirtualClock

GPU1 = Size("1-gpu", 1)
GPU8 = Size("8-gpu", 8)


class ScriptedProvider:
    """Offers fixed prices. ``script`` queues errors per (region, market); empty = success."""

    def __init__(
        self,
        name: str,
        prices: dict[tuple[str, Market], float],
        clock: VirtualClock,
    ) -> None:
        self._name = name
        self.prices = prices
        self.clock = clock
        self.script: dict[tuple[str, Market], deque[LaunchError]] = defaultdict(deque)
        self.calls: list[Offer] = []
        self.terminated: list[str] = []
        self._n = 0

    @property
    def name(self) -> str:
        return self._name

    def fail(self, region: str, *errors: LaunchError, market: Market = Market.ON_DEMAND) -> None:
        self.script[(region, market)].extend(errors)

    def offers(self, size: Size) -> list[Offer]:
        return [
            Offer(self.name, region, size, price * size.gpus, market)
            for (region, market), price in self.prices.items()
        ]

    def launch(self, offer: Offer) -> Server:
        self.calls.append(offer)
        queue = self.script[(offer.region, offer.market)]
        if queue:
            raise queue.popleft()
        self._n += 1
        return Server(f"{self.name}-{self._n}", offer, self.clock.now())

    def terminate(self, server: Server) -> None:
        self.terminated.append(server.id)


@pytest.fixture
def clock() -> VirtualClock:
    return VirtualClock()


@pytest.fixture
def two_clouds(clock: VirtualClock) -> tuple[ScriptedProvider, ScriptedProvider]:
    a = ScriptedProvider(
        "cloud-a",
        {
            ("us-east", Market.ON_DEMAND): 4.0,
            ("eu-west", Market.ON_DEMAND): 4.5,
            ("us-east", Market.SPOT): 1.5,
        },
        clock,
    )
    b = ScriptedProvider(
        "gpu-cloud-b",
        {("us-east", Market.ON_DEMAND): 3.0, ("eu-west", Market.ON_DEMAND): 3.5},
        clock,
    )
    return a, b
