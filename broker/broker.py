"""The broker: tries offers across providers and regions until one launches."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from broker.models import Market, NoStock, Offer, QuotaFull, Server, Size, Throttled
from broker.policy import Policy
from broker.provider import Clock, Provider, SystemClock


class Outcome(StrEnum):
    """What happened to one candidate offer."""

    PLACED = "placed"
    REJECTED_BY_POLICY = "rejected-by-policy"
    OVER_CEILING = "over-ceiling"
    COOLING_DOWN = "cooling-down"
    NO_STOCK = "no-stock"
    QUOTA_FULL = "quota-full"
    THROTTLED = "throttled"


@dataclass(frozen=True)
class TraceEntry:
    offer: Offer
    outcome: Outcome
    detail: str = ""

    def __str__(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"{self.outcome:<18} {self.offer}{suffix}"


@dataclass
class Placement:
    """The result of one placement: a server (or None) and why each candidate was skipped."""

    size: Size
    policy: str
    server: Server | None = None
    trace: list[TraceEntry] = field(default_factory=list)
    elapsed_s: float = 0.0
    launch_calls: int = 0

    @property
    def ok(self) -> bool:
        return self.server is not None

    def explain(self) -> str:
        head = f"place {self.size.name} with policy {self.policy!r}: "
        head += f"placed on {self.server.offer}" if self.server else "FAILED"
        head += f" after {self.launch_calls} launch call(s), {self.elapsed_s:.1f}s"
        return "\n".join([head, *(f"  {e}" for e in self.trace)])


@dataclass(frozen=True)
class Ceilings:
    """Our own GPU budget caps, counted from servers the broker holds.

    Attributes:
        per_provider: Max GPUs held at each provider.
        per_region: Max GPUs held at each (provider, region).
    """

    per_provider: dict[str, int] = field(default_factory=dict)
    per_region: dict[tuple[str, str], int] = field(default_factory=dict)


@dataclass(frozen=True)
class RetryConfig:
    """Backoff for Throttled errors: base * factor**attempt, capped at max_delay_s."""

    max_retries: int = 3
    base_delay_s: float = 1.0
    factor: float = 2.0
    max_delay_s: float = 30.0

    def delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_delay_s)
        return min(self.base_delay_s * self.factor**attempt, self.max_delay_s)


@dataclass(frozen=True)
class ReclaimNotice:
    """Sent to the notice callback after a spot server is reclaimed."""

    reclaimed: Server
    replacement: Placement


class Broker:
    """Places GPU server requests across providers and regions.

    Args:
        providers: The providers to use.
        policy: Default policy for :meth:`place`.
        ceilings: Our own GPU caps per provider and per region.
        cooldown_s: After a NoStock, skip that (provider, region, size, market)
            for this long. 0 turns cool-downs off.
        retry: Backoff settings for Throttled errors.
        clock: Time source (virtual in tests and the simulator).
    """

    def __init__(
        self,
        providers: Iterable[Provider],
        policy: Policy | None = None,
        *,
        ceilings: Ceilings | None = None,
        cooldown_s: float = 300.0,
        retry: RetryConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.providers: dict[str, Provider] = {p.name: p for p in providers}
        self.policy = policy or Policy()
        self.ceilings = ceilings or Ceilings()
        self.cooldown_s = cooldown_s
        self.retry = retry or RetryConfig()
        self.clock: Clock = clock or SystemClock()
        self.held: dict[str, Server] = {}
        self._cool_until: dict[tuple[str, str, str, Market], float] = {}

    # ---- public API -----------------------------------------------------

    def place(self, size: Size, policy: Policy | None = None) -> Placement:
        """Try candidates in policy order and return the first that launches."""
        policy = policy or self.policy
        start = self.clock.now()
        placement = Placement(size=size, policy=policy.name)

        offers = [o for p in self.providers.values() for o in p.offers(size)]
        candidates, rejected = policy.rank(offers)
        placement.trace.extend(
            TraceEntry(o, Outcome.REJECTED_BY_POLICY, why) for o, why in rejected
        )

        for offer in candidates:
            skip = self._precheck(offer)
            if skip is not None:
                placement.trace.append(skip)
                continue
            entry, server = self._try_launch(offer, placement)
            placement.trace.append(entry)
            if server is not None:
                self.held[server.id] = server
                placement.server = server
                break

        placement.elapsed_s = self.clock.now() - start
        return placement

    def release(self, server: Server) -> None:
        """Terminate a server and stop counting it against ceilings."""
        if self.held.pop(server.id, None) is not None:
            self.providers[server.offer.provider].terminate(server)

    def reclaim(
        self,
        server: Server,
        notice: Callable[[ReclaimNotice], None] | None = None,
        policy: Policy | None = None,
    ) -> Placement:
        """Handle a spot reclaim: forget the server and re-place on-demand.

        The provider has already taken the server back, so it is not terminated.
        The replacement uses the same policy with spot turned off. ``notice`` is
        called with the outcome either way.
        """
        self.held.pop(server.id, None)
        base = policy or self.policy
        replacement = self.place(server.offer.size, base.on_demand_only())
        if notice is not None:
            notice(ReclaimNotice(reclaimed=server, replacement=replacement))
        return replacement

    def is_cooling(self, offer: Offer) -> bool:
        return self._cool_until.get(offer.key, float("-inf")) > self.clock.now()

    def gpus_held(self, provider: str, region: str | None = None) -> int:
        return sum(
            s.offer.size.gpus
            for s in self.held.values()
            if s.offer.provider == provider and (region is None or s.offer.region == region)
        )

    # ---- internals ------------------------------------------------------

    def _precheck(self, offer: Offer) -> TraceEntry | None:
        """Cheap checks that need no API call: cool-down and our own ceilings."""
        if self.is_cooling(offer):
            left = self._cool_until[offer.key] - self.clock.now()
            return TraceEntry(
                offer, Outcome.COOLING_DOWN, f"out of stock recently, {left:.0f}s left"
            )

        gpus = offer.size.gpus
        cap = self.ceilings.per_provider.get(offer.provider)
        if cap is not None:
            used = self.gpus_held(offer.provider)
            if used + gpus > cap:
                return TraceEntry(
                    offer, Outcome.OVER_CEILING, f"provider cap {used}+{gpus}>{cap} GPUs"
                )
        cap = self.ceilings.per_region.get((offer.provider, offer.region))
        if cap is not None:
            used = self.gpus_held(offer.provider, offer.region)
            if used + gpus > cap:
                return TraceEntry(
                    offer, Outcome.OVER_CEILING, f"region cap {used}+{gpus}>{cap} GPUs"
                )
        return None

    def _try_launch(self, offer: Offer, placement: Placement) -> tuple[TraceEntry, Server | None]:
        """Launch with backoff on Throttled. NoStock and QuotaFull return at once."""
        provider = self.providers[offer.provider]
        for attempt in range(self.retry.max_retries + 1):
            placement.launch_calls += 1
            try:
                server = provider.launch(offer)
            except NoStock as e:
                if self.cooldown_s > 0:
                    self._cool_until[offer.key] = self.clock.now() + self.cooldown_s
                return TraceEntry(offer, Outcome.NO_STOCK, str(e)), None
            except QuotaFull as e:
                return TraceEntry(offer, Outcome.QUOTA_FULL, str(e)), None
            except Throttled as e:
                if attempt == self.retry.max_retries:
                    return (
                        TraceEntry(offer, Outcome.THROTTLED, f"gave up after {attempt + 1} tries"),
                        None,
                    )
                self.clock.sleep(self.retry.delay(attempt, e.retry_after))
                continue
            detail = f"after {attempt} throttle retries" if attempt else ""
            return TraceEntry(offer, Outcome.PLACED, detail), server
        raise AssertionError("unreachable")  # pragma: no cover
