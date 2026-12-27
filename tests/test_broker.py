from __future__ import annotations

import pytest

from broker import (
    Broker,
    Ceilings,
    Market,
    NoStock,
    Outcome,
    Policy,
    QuotaFull,
    ReclaimNotice,
    RetryConfig,
    Throttled,
    VirtualClock,
)
from tests.conftest import GPU1, GPU8, ScriptedProvider

Clouds = tuple[ScriptedProvider, ScriptedProvider]
OD = Policy(name="od", allow_spot=False)


def test_places_on_first_candidate(two_clouds: Clouds, clock: VirtualClock) -> None:
    broker = Broker(two_clouds, OD, clock=clock)
    p = broker.place(GPU1)
    assert p.ok and p.server is not None
    assert (p.server.offer.provider, p.server.offer.region) == ("gpu-cloud-b", "us-east")
    assert p.launch_calls == 1
    assert p.server.id in broker.held


def test_falls_through_on_no_stock_and_quota(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", NoStock("empty"))
    b.fail("eu-west", QuotaFull("quota"))
    broker = Broker(two_clouds, OD, clock=clock)
    p = broker.place(GPU1)
    assert p.server is not None and p.server.offer.provider == "cloud-a"
    assert [e.outcome for e in p.trace if e.outcome is not Outcome.REJECTED_BY_POLICY] == [
        Outcome.NO_STOCK,
        Outcome.QUOTA_FULL,
        Outcome.PLACED,
    ]
    assert "no-stock" in p.explain() and "spot not allowed" in p.explain()


def test_all_candidates_fail(two_clouds: Clouds, clock: VirtualClock) -> None:
    a, b = two_clouds
    for prov in (a, b):
        for region in ("us-east", "eu-west"):
            prov.fail(region, NoStock())
    p = Broker(two_clouds, OD, clock=clock).place(GPU1)
    assert not p.ok
    assert "FAILED" in p.explain()
    assert p.launch_calls == 4


def test_provider_ceiling(two_clouds: Clouds, clock: VirtualClock) -> None:
    broker = Broker(two_clouds, OD, ceilings=Ceilings(per_provider={"gpu-cloud-b": 8}), clock=clock)
    first = broker.place(GPU8)
    assert first.server is not None and first.server.offer.provider == "gpu-cloud-b"
    second = broker.place(GPU1)
    assert second.server is not None and second.server.offer.provider == "cloud-a"
    skipped = [e for e in second.trace if e.outcome is Outcome.OVER_CEILING]
    assert len(skipped) == 2 and "provider cap 8+1>8" in skipped[0].detail


def test_region_ceiling_frees_on_release(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    broker = Broker(
        two_clouds, OD, ceilings=Ceilings(per_region={("gpu-cloud-b", "us-east"): 1}), clock=clock
    )
    first = broker.place(GPU1)
    assert first.server is not None and first.server.offer.region == "us-east"
    second = broker.place(GPU1)
    assert second.server is not None and second.server.offer.region == "eu-west"
    assert broker.gpus_held("gpu-cloud-b") == 2

    broker.release(first.server)
    assert b.terminated == [first.server.id]
    third = broker.place(GPU1)
    assert third.server is not None and third.server.offer.region == "us-east"


def test_cooldown_skips_then_expires(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", NoStock())
    broker = Broker(two_clouds, OD, cooldown_s=300, clock=clock)

    broker.place(GPU1)  # marks gpu-cloud-b/us-east as out of stock
    calls_before = len(b.calls)
    p = broker.place(GPU1)
    cooling = [e for e in p.trace if e.outcome is Outcome.COOLING_DOWN]
    assert len(cooling) == 1 and cooling[0].offer.region == "us-east"
    assert len(b.calls) == calls_before + 1  # only eu-west was called

    clock.sleep(301)
    p = broker.place(GPU1)
    assert p.server is not None and p.server.offer.region == "us-east"
    assert not any(e.outcome is Outcome.COOLING_DOWN for e in p.trace)


def test_cooldown_is_per_size(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", NoStock())
    broker = Broker(two_clouds, OD, cooldown_s=300, clock=clock)
    broker.place(GPU8)
    p = broker.place(GPU1)
    assert p.server is not None and p.server.offer.region == "us-east"


def test_cooldown_disabled(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", NoStock(), NoStock())
    broker = Broker(two_clouds, OD, cooldown_s=0, clock=clock)
    broker.place(GPU1)
    p = broker.place(GPU1)
    assert p.trace[1].outcome is Outcome.NO_STOCK  # called again, no cool-down


def test_throttle_retries_with_backoff(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", Throttled(), Throttled())
    retry = RetryConfig(max_retries=3, base_delay_s=1.0, factor=2.0)
    p = Broker(two_clouds, OD, retry=retry, clock=clock).place(GPU1)
    assert p.server is not None and p.server.offer.region == "us-east"
    assert p.launch_calls == 3
    assert p.elapsed_s == pytest.approx(1.0 + 2.0)
    placed = next(e for e in p.trace if e.outcome is Outcome.PLACED)
    assert placed.detail == "after 2 throttle retries"


def test_throttle_honours_retry_after(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", Throttled(retry_after=7.0))
    p = Broker(two_clouds, OD, clock=clock).place(GPU1)
    assert p.ok and p.elapsed_s == pytest.approx(7.0)


def test_throttle_gives_up_then_falls_through(two_clouds: Clouds, clock: VirtualClock) -> None:
    _, b = two_clouds
    b.fail("us-east", *(Throttled() for _ in range(3)))
    retry = RetryConfig(max_retries=2, base_delay_s=1.0, factor=2.0)
    p = Broker(two_clouds, OD, retry=retry, clock=clock).place(GPU1)
    assert p.server is not None and p.server.offer.region == "eu-west"
    gave_up = next(e for e in p.trace if e.outcome is Outcome.THROTTLED)
    assert gave_up.detail == "gave up after 3 tries"
    assert p.elapsed_s == pytest.approx(1.0 + 2.0)


def test_backoff_is_capped() -> None:
    retry = RetryConfig(base_delay_s=1.0, factor=10.0, max_delay_s=5.0)
    assert [retry.delay(i, None) for i in range(3)] == [1.0, 5.0, 5.0]
    assert retry.delay(0, 60.0) == 5.0


def test_spot_reclaim_replaces_on_demand(two_clouds: Clouds, clock: VirtualClock) -> None:
    a, _ = two_clouds
    broker = Broker(two_clouds, Policy(name="cheap"), clock=clock)
    spot = broker.place(GPU1).server
    assert spot is not None and spot.offer.market is Market.SPOT

    notices: list[ReclaimNotice] = []
    replacement = broker.reclaim(spot, notices.append)

    assert replacement.server is not None
    assert replacement.server.offer.market is Market.ON_DEMAND
    assert replacement.policy == "cheap+on-demand"
    assert spot.id not in broker.held and replacement.server.id in broker.held
    assert a.terminated == []  # provider already took it back
    assert len(notices) == 1 and notices[0].reclaimed == spot
    assert notices[0].replacement is replacement


def test_reclaim_notice_on_failed_replacement(two_clouds: Clouds, clock: VirtualClock) -> None:
    a, b = two_clouds
    broker = Broker(two_clouds, Policy(allowed_regions=frozenset({"us-east"})), clock=clock)
    spot = broker.place(GPU1).server
    assert spot is not None
    a.fail("us-east", NoStock())
    b.fail("us-east", NoStock())
    notices: list[ReclaimNotice] = []
    broker.reclaim(spot, notices.append)
    assert len(notices) == 1 and not notices[0].replacement.ok
