from __future__ import annotations

from dataclasses import asdict

import pytest

from broker import Market, NoStock, Offer, QuotaFull, Size, VirtualClock
from sim.__main__ import main
from sim.engine import default_scenarios, make_requests, run
from sim.fakes import FakeProvider, RegionSpec


def test_same_seed_same_results() -> None:
    for scenario in default_scenarios():
        assert asdict(run(scenario, 150, seed=7)) == asdict(run(scenario, 150, seed=7))


def test_different_seed_different_requests() -> None:
    assert make_requests(50, seed=1) != make_requests(50, seed=2)
    assert len(make_requests(50, seed=1)) == 50


def test_fallback_beats_single_provider_and_cooldown_saves_calls() -> None:
    single, multi, cooled, _ = (run(s, 300, seed=7) for s in default_scenarios())
    assert multi.success_rate > single.success_rate
    assert cooled.launch_calls < multi.launch_calls
    assert sum(multi.per_provider.values()) == multi.placed


def test_on_demand_only_never_reclaimed() -> None:
    od = default_scenarios()[-1]
    assert run(od, 200, seed=3).reclaims == 0


def test_cli_prints_tables(capsys: pytest.CaptureFixture[str]) -> None:
    main(["--requests", "40", "--seed", "7"])
    out = capsys.readouterr().out
    assert "| single provider |" in out and "Placements per provider" in out


def test_fake_provider_stock_and_quota() -> None:
    clock = VirtualClock()
    spec = RegionSpec(capacity=10, quota=4, price_per_gpu_hour=1.0, load=0.5)
    p = FakeProvider("cloud-x", {"r1": spec}, clock=clock, seed=1)
    offer = Offer("cloud-x", "r1", Size("4-gpu", 4), 4.0)
    server = p.launch(offer)
    with pytest.raises(QuotaFull):
        p.launch(offer)
    p.terminate(server)
    p.others["r1"] = 8
    with pytest.raises(NoStock):
        p.launch(offer)


def test_fake_provider_reclaims_spot_when_tight() -> None:
    clock = VirtualClock()
    spec = RegionSpec(capacity=10, quota=10, price_per_gpu_hour=1.0, load=1.0)
    p = FakeProvider("cloud-x", {"r1": spec}, clock=clock, seed=1, reclaim_p=1.0)
    p.others["r1"] = 0
    spot = p.launch(Offer("cloud-x", "r1", Size("8-gpu", 8), 4.0, Market.SPOT))
    reclaimed: list[object] = []
    for _ in range(20):
        reclaimed += p.tick()
    assert reclaimed == [spot]
    assert p.ours["r1"] == 0
