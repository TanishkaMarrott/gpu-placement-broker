# gpu-placement-broker

A small Python library and simulator for placing GPU server requests across
several cloud providers and regions, when GPUs keep running out.

No dependencies beyond the standard library. Providers are pluggable; the ones
here are fakes, so nothing calls a real cloud.

## The problem

If you run GPU servers on more than one cloud, "launch a server" fails often,
for reasons that have nothing to do with your code:

- **Stock-outs.** The region simply has no free GPUs of that size right now.
  It may have some in ten minutes, or tomorrow.
- **Quotas.** Your account may hold only so many GPUs per region, and raising
  the limit takes days.
- **Throttling.** Burst-launch twenty servers and the provider API starts
  returning "slow down".
- **Spot reclaim.** Spot servers are cheap until the provider takes them back
  with short notice, and then the workload needs a new home.
- **Your own limits.** Budget caps per provider, and data-residency rules that
  say some workloads may only run in certain regions.

A single "try region X on provider Y" call fails all the time. The broker turns
it into "try the best allowed option, then the next, and tell me why each one
was skipped".

## Design

```mermaid
flowchart LR
    R[place size] --> O[collect offers<br/>from every provider]
    O --> P{policy<br/>filter + order}
    P -- rejected --> T[(decision trace)]
    P --> C{next candidate}
    C --> CD{cooling down?}
    CD -- yes --> T
    CD -- no --> CE{over our<br/>GPU ceiling?}
    CE -- yes --> T
    CE -- no --> L[provider.launch]
    L -- Throttled --> B[back off] --> L
    L -- NoStock --> M[start cool-down] --> T
    L -- QuotaFull --> T
    T --> C
    L -- ok --> S[Placement:<br/>server + trace]
    X[spot reclaim] --> RP[re-place on-demand] --> N[notice callback]
```

| Piece | What it does |
| --- | --- |
| `Provider` (protocol) | `offers(size) -> list[Offer]`, `launch(offer) -> Server`, `terminate(server)`. `launch` raises `NoStock`, `QuotaFull` or `Throttled`. |
| `Offer` | provider, region, size, price per hour, spot or on-demand. |
| `Policy` | which offers are allowed and in what order. |
| `Ceilings` | our own GPU caps per provider and per (provider, region), counted from servers the broker holds. |
| `Broker.place(size)` | tries candidates in order, returns a `Placement` with the server (or none) and the full decision trace. |
| `Broker.reclaim(server, notice)` | a spot server was taken back: re-place on-demand and call `notice`. |
| `Broker.release(server)` | terminate and stop counting it against ceilings. |

What happens on each failure:

| Provider says | Broker does |
| --- | --- |
| `NoStock` | moves to the next candidate, and puts that (provider, region, size, market) on a cool-down so a burst of requests doesn't keep hitting an empty region. |
| `QuotaFull` | moves to the next candidate. |
| `Throttled` | retries the same candidate with exponential backoff (or the provider's `retry_after`), then gives up and moves on. |

Time comes from an injected `Clock`, so tests and the simulator run on virtual
time and are fully deterministic.

### A decision trace

```text
place 8-gpu with policy 'eu-us-on-demand': placed on cloud-a/eu-west/8-gpu/on-demand @ $35.20/h after 4 launch call(s), 1.0s
  rejected-by-policy cloud-a/us-east/8-gpu/spot @ $14.40/h (spot not allowed by policy)
  no-stock           gpu-cloud-b/us-east/8-gpu/on-demand @ $26.40/h (0 GPUs free)
  quota-full         gpu-cloud-b/eu-west/8-gpu/on-demand @ $28.00/h (quota 64 GPUs)
  over-ceiling       cloud-a/us-east/8-gpu/on-demand @ $32.00/h (region cap 0+8>0 GPUs)
  placed             cloud-a/eu-west/8-gpu/on-demand @ $35.20/h
```

(The `gpu-cloud-b/eu-west` line was throttled once before the quota error;
retries that end in a different outcome are folded into that outcome.)

## Policies

`Policy` fields, all optional:

| Field | Meaning |
| --- | --- |
| `order` | `CHEAPEST` (price first, preference breaks ties) or `PREFERRED` (provider preference first, price within a provider). |
| `preferred_providers` | provider names, most preferred first. |
| `allowed_providers` | use only these providers. |
| `allowed_regions` | data-residency allow-list. |
| `allow_spot` | `False` = on-demand only. |
| `max_price_per_hour` | skip anything dearer. |

```python
from broker import Broker, Ceilings, Policy, Size

eu_only = Policy(
    name="eu-training",
    preferred_providers=("cloud-b", "cloud-a"),
    allowed_regions=frozenset({"eu-west", "eu-central"}),
    allow_spot=True,
)
broker = Broker(
    providers,
    eu_only,
    ceilings=Ceilings(per_provider={"cloud-a": 64}, per_region={("cloud-b", "eu-west"): 32}),
    cooldown_s=120,
)
placement = broker.place(Size("8-gpu", 8))
print(placement.explain())
```

## Simulator

`sim/` is a discrete-event simulator. Three fake providers (`cloud-a`,
`cloud-b`, `gpu-cloud-c`) have a fixed number of GPUs per region. Other
tenants' demand follows a seeded random walk, so free stock drains and refills.
When a region gets tight the provider sometimes reclaims our spot servers there.
Requests arrive in bursts (a team launching several servers at once), run for
about two hours on average, and end. Every policy sees the same requests and
the same market for a given seed.

All names, regions, capacities, quotas and prices are made up for illustration.
They are not anyone's real prices or terms.

```console
$ python -m sim --requests 500 --seed 7
```

Real output of that command:

| policy | placed | success | avg $/GPU-h | time-to-place p50 / p95 (s) | launch calls | spot reclaims (re-placed) |
|---|---:|---:|---:|---:|---:|---:|
| single provider | 413/500 | 82.6% | 2.20 | 26 / 32 | 1419 | 97 (67) |
| multi-provider fallback | 480/500 | 96.0% | 1.96 | 26 / 44 | 1519 | 91 (89) |
| fallback + cool-down | 481/500 | 96.2% | 1.96 | 20 / 38 | 877 | 84 (83) |
| fallback + cool-down, on-demand only | 478/500 | 95.6% | 3.36 | 38 / 55 | 858 | 0 (0) |

Placements per provider:

| policy | cloud-a | cloud-b | gpu-cloud-c |
|---|---:|---:|---:|
| single provider | 413 | 0 | 0 |
| multi-provider fallback | 320 | 142 | 18 |
| fallback + cool-down | 317 | 144 | 20 |
| fallback + cool-down, on-demand only | 116 | 188 | 174 |

How to read it:

- **Fallback across providers** lifts success from 83% to 96%. One provider's
  stock and quota run out; three rarely do at once.
- **Cool-down** gives the same success with **42% fewer launch calls**
  (1519 → 877), and p95 time-to-place drops from 44 s to 38 s. Without it, every
  request in a burst asks the same empty region first.
- **Spot** cuts the cost per GPU-hour by about 40% (1.96 vs 3.36), even after
  paying on-demand for the replacements. On-demand only has no reclaims.
- More re-placements succeed with fallback (89 of 91) than with one provider
  (67 of 97).

`avg $/GPU-h` is total spend divided by GPU-hours actually run, replacements
included. Time-to-place counts API latency and backoff for that one request.
Change `--seed` to see the spread; the ranking holds, the exact numbers move.

## Run it

```console
$ python3.12 -m venv .venv && . .venv/bin/activate
$ pip install -e '.[dev]'
$ python -m sim --requests 500 --seed 7
$ pytest
$ ruff check . && ruff format --check . && mypy
```

## Plug in a real provider

Write a class with a `name` and three methods, and map the cloud's errors to
the broker's three exceptions. Nothing needs to inherit from anything.

```python
from broker import Market, NoStock, Offer, QuotaFull, Server, Size, Throttled


class MyCloud:
    name = "cloud-a"

    def __init__(self, client, regions: list[str], price_book: dict[tuple[str, str], float]):
        self.client = client  # your SDK client
        self.regions = regions
        self.price_book = price_book  # (region, size name) -> $/h, from your own pricing source

    def offers(self, size: Size) -> list[Offer]:
        return [
            Offer(self.name, r, size, self.price_book[(r, size.name)], Market.ON_DEMAND)
            for r in self.regions
            if (r, size.name) in self.price_book
        ]

    def launch(self, offer: Offer) -> Server:
        try:
            vm = self.client.create_instance(region=offer.region, shape=offer.size.name)
        except self.client.CapacityError as e:  # "insufficient capacity" style errors
            raise NoStock(str(e)) from e
        except self.client.LimitExceeded as e:  # account quota errors
            raise QuotaFull(str(e)) from e
        except self.client.RateLimited as e:  # HTTP 429 / request limit
            raise Throttled(str(e), retry_after=e.retry_after) from e
        return Server(vm.id, offer, launched_at=vm.created_at)

    def terminate(self, server: Server) -> None:
        self.client.delete_instance(server.id)
```

(`create_instance`, `CapacityError` and the rest are placeholders for whatever
your SDK calls them.) For spot reclaim, wire the provider's interruption
notice (webhook, metadata endpoint, event stream) to
`broker.reclaim(server, notice=...)`.

Notes for production use:

- `Broker` is single-threaded and keeps state in memory. Behind a service, put
  one broker per process behind a lock, or move `held` and the cool-down table
  to shared storage.
- Feed `held` from the provider's real inventory at start-up, so ceilings count
  servers launched before a restart.
- Keep the cool-down short (one to a few minutes). Too long and you skip
  regions that have already refilled.

## Layout

```text
broker/      library: models, Provider protocol, Policy, Broker
sim/         fake providers, event loop, CLI (python -m sim)
tests/       pytest suite
```

## License

MIT. See [LICENSE](LICENSE).
