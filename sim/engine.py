"""Discrete-event simulator: requests arrive, run for a while, and end.

Every scenario with the same seed sees the same requests and the same
other-tenant demand, so differences between scenarios come from the policy.
"""

from __future__ import annotations

import heapq
import random
from collections import Counter
from dataclasses import dataclass, field
from itertools import count

from broker import Broker, Ceilings, Policy, ReclaimNotice, Server, Size, VirtualClock
from sim.fakes import FakeProvider, Latency, RegionSpec

SIZES: list[tuple[Size, float]] = [
    (Size("1-gpu", 1), 0.60),
    (Size("4-gpu", 4), 0.25),
    (Size("8-gpu", 8), 0.15),
]
PROVIDERS = ("cloud-a", "cloud-b", "gpu-cloud-c")
TICK_S = 60.0


@dataclass(frozen=True)
class Request:
    id: int
    arrive_at: float
    size: Size
    duration_s: float


@dataclass(frozen=True)
class Scenario:
    name: str
    policy: Policy
    cooldown_s: float


@dataclass
class SimResult:
    scenario: str
    requests: int = 0
    placed: int = 0
    dollars: float = 0.0
    gpu_hours: float = 0.0
    time_to_place_s: list[float] = field(default_factory=list)
    launch_calls: int = 0
    per_provider: Counter[str] = field(default_factory=Counter)
    reclaims: int = 0
    reclaims_replaced: int = 0

    @property
    def success_rate(self) -> float:
        return self.placed / self.requests if self.requests else 0.0

    @property
    def avg_price_per_gpu_hour(self) -> float:
        """Spend divided by GPU-hours actually run, replacements included."""
        return self.dollars / self.gpu_hours if self.gpu_hours else 0.0

    def bill(self, server: Server, until: float) -> None:
        hours = max(0.0, until - server.launched_at) / 3600
        self.dollars += server.offer.price_per_hour * hours
        self.gpu_hours += server.offer.size.gpus * hours

    def ttp(self, q: float) -> float:
        """Time-to-place percentile (0-100) over successful placements."""
        data = sorted(self.time_to_place_s)
        if not data:
            return 0.0
        return data[min(len(data) - 1, int(q / 100 * len(data)))]


def default_scenarios() -> list[Scenario]:
    prefer = ("cloud-b", "cloud-a", "gpu-cloud-c")
    multi = Policy(name="multi", preferred_providers=prefer)
    return [
        Scenario(
            "single provider",
            Policy(name="single", allowed_providers=frozenset({"cloud-a"})),
            cooldown_s=0,
        ),
        Scenario("multi-provider fallback", multi, cooldown_s=0),
        Scenario("fallback + cool-down", multi, cooldown_s=120),
        Scenario(
            "fallback + cool-down, on-demand only",
            Policy(name="multi-od", preferred_providers=prefer, allow_spot=False),
            cooldown_s=120,
        ),
    ]


def build_providers(seed: int, clock: VirtualClock) -> list[FakeProvider]:
    """Three illustrative providers. Names, sizes and prices are made up."""
    return [
        FakeProvider(
            "cloud-a",
            {
                "us-east": RegionSpec(capacity=480, quota=160, price_per_gpu_hour=4.10),
                "us-west": RegionSpec(capacity=320, quota=96, price_per_gpu_hour=4.00),
                "eu-west": RegionSpec(capacity=240, quota=64, price_per_gpu_hour=4.40),
            },
            clock=clock,
            seed=seed,
            spot_discount=0.45,
            throttle_p=0.05,
        ),
        FakeProvider(
            "cloud-b",
            {
                "us-east": RegionSpec(capacity=320, quota=128, price_per_gpu_hour=3.30),
                "eu-west": RegionSpec(capacity=200, quota=64, price_per_gpu_hour=3.50),
            },
            clock=clock,
            seed=seed,
            spot_discount=0.55,
            throttle_p=0.05,
        ),
        FakeProvider(
            "gpu-cloud-c",
            {
                "us-east": RegionSpec(capacity=160, quota=96, price_per_gpu_hour=2.50, load=0.8),
                "eu-west": RegionSpec(capacity=96, quota=48, price_per_gpu_hour=2.70, load=0.8),
            },
            clock=clock,
            seed=seed,
            throttle_p=0.15,
            latency=Latency(ok=45.0, no_stock=10.0),
            volatility=0.05,
        ),
    ]


def make_requests(
    n: int,
    seed: int,
    mean_burst_gap_s: float = 240.0,
    mean_burst_size: float = 6.0,
    mean_duration_s: float = 7200.0,
) -> list[Request]:
    """Requests arrive in bursts (a team or a job launching several servers at once).

    Burst starts are Poisson; each burst has a geometric number of requests of
    one size, a few seconds apart.
    """
    rng = random.Random(f"{seed}:requests")
    sizes = [s for s, _ in SIZES]
    weights = [w for _, w in SIZES]
    t = 0.0
    out: list[Request] = []
    while len(out) < n:
        t += rng.expovariate(1 / mean_burst_gap_s)
        size = rng.choices(sizes, weights)[0]
        burst = 1
        while rng.random() > 1 / mean_burst_size:
            burst += 1
        at = t
        for _ in range(min(burst, n - len(out))):
            at += rng.uniform(1.0, 5.0)
            out.append(Request(len(out), at, size, rng.expovariate(1 / mean_duration_s)))
    return out


def run(scenario: Scenario, n_requests: int, seed: int) -> SimResult:
    clock = VirtualClock()
    providers = build_providers(seed, clock)
    broker = Broker(
        providers,
        scenario.policy,
        ceilings=Ceilings(per_provider={"gpu-cloud-c": 96}),
        cooldown_s=scenario.cooldown_s,
        clock=clock,
    )
    result = SimResult(scenario=scenario.name, requests=n_requests)
    requests = make_requests(n_requests, seed)

    seq = count()
    events: list[tuple[float, int, str, object]] = []
    for req in requests:
        heapq.heappush(events, (req.arrive_at, next(seq), "arrive", req))
    horizon = requests[-1].arrive_at if requests else 0.0
    t = 0.0
    while t <= horizon:
        heapq.heappush(events, (t, next(seq), "tick", None))
        t += TICK_S

    running: dict[str, int] = {}  # server id -> request id
    current: dict[int, Server] = {}  # request id -> server

    def on_reclaim(notice: ReclaimNotice) -> None:
        result.reclaims += 1
        result.bill(notice.reclaimed, clock.now())
        req_id = running.pop(notice.reclaimed.id)
        new = notice.replacement.server
        if new is None:
            current.pop(req_id, None)
            return
        result.reclaims_replaced += 1
        result.launch_calls += notice.replacement.launch_calls
        running[new.id] = req_id
        current[req_id] = new

    while events:
        when, _, kind, payload = heapq.heappop(events)
        if when > horizon and kind == "end":
            break  # stop once the last request has arrived and been handled
        clock.advance_to(when)
        if kind == "tick":
            for provider in providers:
                for server in provider.tick():
                    if server.id in broker.held:
                        broker.reclaim(server, on_reclaim)
        elif kind == "arrive":
            assert isinstance(payload, Request)
            placement = broker.place(payload.size)
            result.launch_calls += placement.launch_calls
            if placement.server is None:
                continue
            server = placement.server
            result.placed += 1
            result.per_provider[server.offer.provider] += 1
            result.time_to_place_s.append(placement.elapsed_s)
            running[server.id] = payload.id
            current[payload.id] = server
            heapq.heappush(events, (when + payload.duration_s, next(seq), "end", payload.id))
        elif kind == "end":
            assert isinstance(payload, int)
            server_or_none = current.pop(payload, None)
            if server_or_none is not None:
                running.pop(server_or_none.id, None)
                result.bill(server_or_none, clock.now())
                broker.release(server_or_none)
    for server in current.values():
        result.bill(server, clock.now())
    return result
