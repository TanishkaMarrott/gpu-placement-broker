"""CLI: ``python -m sim --requests 500 --seed 7``."""

from __future__ import annotations

import argparse

from sim.engine import PROVIDERS, SimResult, default_scenarios, run


def table(results: list[SimResult]) -> str:
    head = (
        "| policy | placed | success | avg $/GPU-h | time-to-place p50 / p95 (s)"
        " | launch calls | spot reclaims (re-placed) |"
    )
    lines = [head, "|---|---:|---:|---:|---:|---:|---:|"]
    for r in results:
        lines.append(
            f"| {r.scenario} | {r.placed}/{r.requests} | {r.success_rate:.1%}"
            f" | {r.avg_price_per_gpu_hour:.2f} | {r.ttp(50):.0f} / {r.ttp(95):.0f}"
            f" | {r.launch_calls} | {r.reclaims} ({r.reclaims_replaced}) |"
        )
    return "\n".join(lines)


def provider_table(results: list[SimResult]) -> str:
    lines = ["| policy | " + " | ".join(PROVIDERS) + " |", "|---|" + "---:|" * len(PROVIDERS)]
    for r in results:
        cells = " | ".join(str(r.per_provider.get(p, 0)) for p in PROVIDERS)
        lines.append(f"| {r.scenario} | {cells} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m sim", description=__doc__)
    parser.add_argument("--requests", type=int, default=500, help="number of requests")
    parser.add_argument("--seed", type=int, default=7, help="random seed")
    args = parser.parse_args(argv)

    results = [run(s, args.requests, args.seed) for s in default_scenarios()]
    print(f"{args.requests} requests, seed {args.seed}\n")
    print(table(results))
    print("\nPlacements per provider\n")
    print(provider_table(results))


if __name__ == "__main__":
    main()
