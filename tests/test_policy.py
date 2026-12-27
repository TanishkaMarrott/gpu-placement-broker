from __future__ import annotations

from broker import Market, Offer, Order, Policy
from tests.conftest import GPU1, ScriptedProvider


def keys(offers: list[Offer]) -> list[str]:
    return [f"{o.provider}/{o.region}/{o.market}" for o in offers]


def all_offers(clouds: tuple[ScriptedProvider, ScriptedProvider]) -> list[Offer]:
    return [o for p in clouds for o in p.offers(GPU1)]


def test_cheapest_first(two_clouds: tuple[ScriptedProvider, ScriptedProvider]) -> None:
    allowed, rejected = Policy().rank(all_offers(two_clouds))
    assert rejected == []
    assert keys(allowed) == [
        "cloud-a/us-east/spot",
        "gpu-cloud-b/us-east/on-demand",
        "gpu-cloud-b/eu-west/on-demand",
        "cloud-a/us-east/on-demand",
        "cloud-a/eu-west/on-demand",
    ]


def test_preferred_provider_order(two_clouds: tuple[ScriptedProvider, ScriptedProvider]) -> None:
    policy = Policy(order=Order.PREFERRED, preferred_providers=("cloud-a", "gpu-cloud-b"))
    allowed, _ = policy.rank(all_offers(two_clouds))
    assert keys(allowed) == [
        "cloud-a/us-east/spot",
        "cloud-a/us-east/on-demand",
        "cloud-a/eu-west/on-demand",
        "gpu-cloud-b/us-east/on-demand",
        "gpu-cloud-b/eu-west/on-demand",
    ]


def test_preference_breaks_price_ties() -> None:
    same = [Offer(p, "r1", GPU1, 2.0) for p in ("x", "y", "z")]
    allowed, _ = Policy(preferred_providers=("z", "x")).rank(same)
    assert [o.provider for o in allowed] == ["z", "x", "y"]


def test_data_residency_allow_list(two_clouds: tuple[ScriptedProvider, ScriptedProvider]) -> None:
    policy = Policy(allowed_regions=frozenset({"eu-west"}))
    allowed, rejected = policy.rank(all_offers(two_clouds))
    assert {o.region for o in allowed} == {"eu-west"}
    assert len(rejected) == 3
    assert all("data-residency" in why for _, why in rejected)


def test_on_demand_only(two_clouds: tuple[ScriptedProvider, ScriptedProvider]) -> None:
    allowed, rejected = Policy(allow_spot=False).rank(all_offers(two_clouds))
    assert all(o.market is Market.ON_DEMAND for o in allowed)
    assert [why for _, why in rejected] == ["spot not allowed by policy"]


def test_allowed_providers_and_price_cap(
    two_clouds: tuple[ScriptedProvider, ScriptedProvider],
) -> None:
    policy = Policy(allowed_providers=frozenset({"cloud-a"}), max_price_per_hour=4.0)
    allowed, _ = policy.rank(all_offers(two_clouds))
    assert keys(allowed) == ["cloud-a/us-east/spot", "cloud-a/us-east/on-demand"]


def test_on_demand_only_copy_keeps_other_rules() -> None:
    base = Policy(name="eu", allowed_regions=frozenset({"eu-west"}))
    od = base.on_demand_only()
    assert od.allow_spot is False
    assert od.allowed_regions == base.allowed_regions
    assert base.allow_spot is True
