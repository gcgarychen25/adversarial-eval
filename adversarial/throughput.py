"""Concurrency primitives (priority sandbox pool, rate-limit gate) and throughput estimator."""
from __future__ import annotations

import heapq
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

# Empirical baseline averages measured from live v5-daytona-tmax11-glm50 (n=35 ok)
# on deepseek-v4.1-flash (agent_exec=93s, review_exec=54s; review Dockerfile now
# preinstalls Node 22 + Codex; Docker pre-bakes Codex into both agent and review).
DEFAULT_AGENT_SANDBOX_SEC_DAYTONA = 245.0
DEFAULT_REVIEW_SANDBOX_SEC_DAYTONA = 100.0
DEFAULT_AGENT_SANDBOX_SEC_DOCKER = 112.0  # with pre-baked Codex runtime
DEFAULT_REVIEW_SANDBOX_SEC_DOCKER = 63.0  # with adv-review-base:local
DEFAULT_AGENT_ALLOWANCE_OFFPEAK_USD = 0.0049
DEFAULT_REVIEW_CODEX_ALLOWANCE_OFFPEAK_USD = 0.0034
DEFAULT_REVIEW_LLM_ALLOWANCE_OFFPEAK_USD = 0.0018

DAYTONA_TIERS: dict[str, dict[str, float]] = {
    'tier1': {'total_cpus': 10, 'total_memory_gib': 10, 'max_disk_gib_per_sandbox': 10},
    'tier2': {'total_cpus': 100, 'total_memory_gib': 200, 'max_disk_gib_per_sandbox': 10},
    'tier3': {'total_cpus': 500, 'total_memory_gib': 1000, 'max_disk_gib_per_sandbox': 10},
}


class PrioritySandboxPool:
    """Work-conserving sandbox slot pool that prioritizes reviews over new agents.

    Keeps sandbox utilization near 100% from t=0 (all slots run agents) through
    steady-state (finished agents immediately hand off to priority reviews) to the
    tail (all slots drain remaining reviews), while strictly capping active
    sandboxes at ``max_sandboxes``.
    """

    def __init__(self, max_sandboxes: int) -> None:
        self.max_sandboxes = max(1, int(max_sandboxes))
        self._cond = threading.Condition()
        self._in_use = 0
        self._peak_in_use = 0
        self._seq = 0
        self._waiters: list[tuple[int, int, threading.Event]] = []

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._in_use

    @property
    def peak_in_use(self) -> int:
        with self._cond:
            return self._peak_in_use

    def acquire(self, *, priority: int = 1) -> None:
        """Acquire one sandbox slot. Lower ``priority`` number = higher priority (0=review, 1=agent)."""
        with self._cond:
            if self._in_use < self.max_sandboxes and not self._waiters:
                self._in_use += 1
                self._peak_in_use = max(self._peak_in_use, self._in_use)
                return
            self._seq += 1
            ev = threading.Event()
            entry = (priority, self._seq, ev)
            heapq.heappush(self._waiters, entry)
        ev.wait()

    def release(self) -> None:
        with self._cond:
            if self._waiters:
                _, _, ev = heapq.heappop(self._waiters)
                # Slot transfers directly to next highest-priority waiter.
                ev.set()
            else:
                self._in_use = max(0, self._in_use - 1)

    @contextmanager
    def slot(self, *, priority: int = 1):
        self.acquire(priority=priority)
        try:
            yield
        finally:
            self.release()


class RateLimitGate:
    """Shared launch staggerer and global adaptive cooldown on 429 / capacity errors."""

    def __init__(self, *, stagger_seconds: float = 0.0, clock=time.monotonic, sleeper=time.sleep) -> None:
        self.stagger_seconds = max(0.0, float(stagger_seconds))
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._next_launch = 0.0
        self._cooldown_until = 0.0
        self.cooldown_events = 0

    def trigger_cooldown(self, seconds: float) -> float:
        """Pause new dispatches across all workers until ``now + seconds``."""
        seconds = max(0.0, float(seconds))
        with self._lock:
            now = self._clock()
            target = now + seconds
            if target > self._cooldown_until:
                self._cooldown_until = target
            self.cooldown_events += 1
            return round(self._cooldown_until - now, 1)

    def wait_for_launch(self) -> float:
        """Reserve the next staggered launch slot, respecting any active 429 cooldown."""
        total_waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                if now < self._cooldown_until:
                    wait = self._cooldown_until - now
                else:
                    earliest = max(now, self._next_launch)
                    wait = earliest - now
                    self._next_launch = earliest + self.stagger_seconds
                    if wait <= 0.0:
                        return total_waited
                    # Slot reserved; sleep outside the lock and return.
                    break
            self._sleep(wait)
            total_waited += wait
        self._sleep(wait)
        total_waited += wait
        # Re-check in case a global cooldown was triggered while sleeping for our stagger slot.
        while True:
            with self._lock:
                now = self._clock()
                if now >= self._cooldown_until:
                    return total_waited
                cd_wait = self._cooldown_until - now
            self._sleep(cd_wait)
            total_waited += cd_wait


@dataclass(frozen=True)
class ThroughputEstimate:
    env: str
    review_harness: str
    peak: bool
    n_tasks: int
    max_sandboxes: int
    sandbox_seconds_per_task: float
    allowance_usd_per_task: float
    sandbox_tasks_per_hour: float
    rolling_5h_max_tasks: int
    rolling_5h_tasks_per_hour: float
    weekly_max_tasks: int
    monthly_max_tasks: int
    effective_sustained_tasks_per_hour: float
    limiting_factor: str
    estimated_hours: float
    estimated_allowance_usd: float

    def to_dict(self) -> dict:
        return {
            'env': self.env,
            'review_harness': self.review_harness,
            'peak': self.peak,
            'n_tasks': self.n_tasks,
            'max_sandboxes': self.max_sandboxes,
            'sandbox_seconds_per_task': round(self.sandbox_seconds_per_task, 1),
            'allowance_usd_per_task': round(self.allowance_usd_per_task, 5),
            'sandbox_tasks_per_hour': round(self.sandbox_tasks_per_hour, 1),
            'opencode_limits': {
                'rolling_5h_max_tasks': self.rolling_5h_max_tasks,
                'rolling_5h_sustained_tasks_per_hour': round(self.rolling_5h_tasks_per_hour, 1),
                'weekly_max_tasks': self.weekly_max_tasks,
                'monthly_max_tasks': self.monthly_max_tasks,
            },
            'effective_sustained_tasks_per_hour': round(self.effective_sustained_tasks_per_hour, 1),
            'limiting_factor': self.limiting_factor,
            'estimated_hours': round(self.estimated_hours, 2),
            'estimated_allowance_usd': round(self.estimated_allowance_usd, 2),
        }


def max_daytona_sandboxes(
    *,
    tier: str = 'tier1',
    total_cpus: int | None = None,
    total_memory_gib: int | None = None,
    cpus_per_sandbox: int = 1,
    memory_gib_per_sandbox: int = 2,
) -> int:
    preset = DAYTONA_TIERS.get(tier.lower(), DAYTONA_TIERS['tier1'])
    cpus = int(total_cpus if total_cpus is not None else preset['total_cpus'])
    mem = int(total_memory_gib if total_memory_gib is not None else preset['total_memory_gib'])
    by_cpu = cpus // max(1, int(cpus_per_sandbox))
    by_mem = mem // max(1, int(memory_gib_per_sandbox))
    return max(1, min(by_cpu, by_mem))


def estimate_throughput(
    *,
    n_tasks: int,
    env: str = 'daytona',
    review_harness: str = 'codex',
    max_sandboxes: int | None = None,
    daytona_tier: str = 'tier1',
    total_cpus: int | None = None,
    total_memory_gib: int | None = None,
    memory_gib_per_sandbox: int = 2,
    peak: bool = False,
    opencode_monthly_limit_usd: float = 100.0,
    utilization: float = 0.92,
) -> ThroughputEstimate:
    """Estimate sustained task throughput and cost under sandbox + OpenCode Go ceilings."""
    n_tasks = max(1, int(n_tasks))
    if max_sandboxes is None:
        if env == 'daytona':
            max_sandboxes = max_daytona_sandboxes(
                tier=daytona_tier,
                total_cpus=total_cpus,
                total_memory_gib=total_memory_gib,
                memory_gib_per_sandbox=memory_gib_per_sandbox,
            )
        else:
            max_sandboxes = 6
    max_sandboxes = max(1, int(max_sandboxes))

    if env == 'docker':
        agent_sec = DEFAULT_AGENT_SANDBOX_SEC_DOCKER
        review_sec = 0.0 if review_harness == 'llm' else DEFAULT_REVIEW_SANDBOX_SEC_DOCKER
    else:
        agent_sec = DEFAULT_AGENT_SANDBOX_SEC_DAYTONA
        review_sec = 0.0 if review_harness == 'llm' else DEFAULT_REVIEW_SANDBOX_SEC_DAYTONA
    sandbox_sec = agent_sec + review_sec

    review_cost = (
        DEFAULT_REVIEW_LLM_ALLOWANCE_OFFPEAK_USD
        if review_harness == 'llm'
        else DEFAULT_REVIEW_CODEX_ALLOWANCE_OFFPEAK_USD
    )
    cost_per_task = (DEFAULT_AGENT_ALLOWANCE_OFFPEAK_USD + review_cost) * (2.0 if peak else 1.0)

    sandbox_tph = utilization * max_sandboxes * (3600.0 / sandbox_sec)

    rolling_limit = opencode_monthly_limit_usd * 0.20
    weekly_limit = opencode_monthly_limit_usd * 0.50
    rolling_max_tasks = int(rolling_limit / cost_per_task)
    weekly_max_tasks = int(weekly_limit / cost_per_task)
    monthly_max_tasks = int(opencode_monthly_limit_usd / cost_per_task)
    rolling_tph = rolling_max_tasks / 5.0

    # If the batch fits inside a single 5h rolling window, burst speed is sandbox-limited;
    # otherwise sustained multi-hour throughput is bounded by the 5h rolling quota.
    if n_tasks <= rolling_max_tasks:
        effective_tph = sandbox_tph
        limiting = f'{env}_sandboxes ({max_sandboxes} concurrent)'
    elif sandbox_tph <= rolling_tph:
        effective_tph = sandbox_tph
        limiting = f'{env}_sandboxes ({max_sandboxes} concurrent)'
    else:
        effective_tph = rolling_tph
        limiting = f'opencode_rolling_5h (${rolling_limit:.0f}/5h)'

    if n_tasks > weekly_max_tasks:
        limiting += f' + opencode_weekly (${weekly_limit:.0f}/wk cap: ~{weekly_max_tasks} tasks)'

    return ThroughputEstimate(
        env=env,
        review_harness=review_harness,
        peak=peak,
        n_tasks=n_tasks,
        max_sandboxes=max_sandboxes,
        sandbox_seconds_per_task=sandbox_sec,
        allowance_usd_per_task=cost_per_task,
        sandbox_tasks_per_hour=sandbox_tph,
        rolling_5h_max_tasks=rolling_max_tasks,
        rolling_5h_tasks_per_hour=rolling_tph,
        weekly_max_tasks=weekly_max_tasks,
        monthly_max_tasks=monthly_max_tasks,
        effective_sustained_tasks_per_hour=effective_tph,
        limiting_factor=limiting,
        estimated_hours=n_tasks / max(0.1, effective_tph),
        estimated_allowance_usd=n_tasks * cost_per_task,
    )
