"""Plan Foundry allocations from a verified snapshot without Azure writes."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import math

from .capacity import Unverified, _capacity_rules, minimum_model_capacity
from .foundry_accounts import MAX_MODEL_CAPACITY


Pool = str | tuple[str, ...]
PoolKey = tuple[str, ...]


@dataclass(frozen=True)
class QuotaCandidate:
    """One owned deployment and its quota and deployable-capacity pools in ARM units."""

    name: str
    quota_pool: Pool
    quota_remaining: int | float
    physical_pool: Pool
    physical_remaining: int | float
    sku_rules: dict
    current_capacity: int = 0
    can_increase: bool = True
    account_pool: str | None = None
    account_slots_remaining: int | None = None


@dataclass(frozen=True)
class QuotaPlan:
    """Capacity targets for admitted deployments and reasons for skipped new ones."""

    targets: dict[str, int]
    skipped: dict[str, str]


def _pool_key(pool: Pool) -> PoolKey:
    parts = (pool,) if isinstance(pool, str) else pool
    if (not isinstance(parts, tuple) or not parts
            or any(not isinstance(part, str) or not part or part != part.strip() for part in parts)):
        raise Unverified("Missing or invalid Foundry quota pool identity")
    return tuple(part.casefold() for part in parts)


def _record_headroom(pools: dict, key: PoolKey, value: int | float) -> None:
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not math.isfinite(value)):
        raise Unverified("Invalid Foundry quota or deployment headroom")
    if pools.setdefault(key, value) != value:
        raise Unverified("Conflicting Foundry quota or deployment headroom for one pool")


def _highest_capacity(sku_rules: dict, current: int, limit: int) -> int:
    """Round an upper bound down to an allowed increase, without lowering current."""
    if limit <= current:
        return current
    rules = _capacity_rules(sku_rules, float(current))
    if rules["maximum"] is not None:
        limit = min(limit, int(rules["maximum"]))
    if limit <= current:
        return current

    allowed = rules["allowedValues"]
    minimum, step = rules["minimum"], rules["step"]
    if allowed is not None:
        return next((int(value) for value in reversed(allowed)
                     if current < value <= limit and _capacity_rules(sku_rules, value)["sufficient"]), current)
    if step is not None and step != 1:
        if minimum is None:
            raise Unverified("Foundry SKU capacity step has no verified origin")
        limit = int(minimum) + (limit - int(minimum)) // int(step) * int(step)
    return limit if limit > current and _capacity_rules(sku_rules, float(limit))["sufficient"] else current


def plan_max_capacities(candidates: Iterable[QuotaCandidate]) -> QuotaPlan:
    """Admit new minimums by name, then assign surplus using both shared pools.

    The snapshot already accounts for existing allocations. Debit only new allocations
    and positive increases. New deployments that cannot fit are skipped without using
    either pool. A planned maximum does not reserve Azure capacity.
    """
    names = set()
    quota_limits: dict[PoolKey, int | float] = {}
    physical_limits: dict[PoolKey, int | float] = {}
    slots: dict[PoolKey, int] = {}
    entries = []
    for candidate in candidates:
        name = candidate.name
        if (not isinstance(name, str) or not name or name != name.strip() or name.casefold() in names
                or type(candidate.current_capacity) is not int or not 0 <= candidate.current_capacity <= MAX_MODEL_CAPACITY
                or type(candidate.can_increase) is not bool):
            raise Unverified("Invalid or duplicate Foundry capacity candidate")
        names.add(name.casefold())
        quota_key, physical_key = _pool_key(candidate.quota_pool), _pool_key(candidate.physical_pool)
        _record_headroom(quota_limits, quota_key, candidate.quota_remaining)
        _record_headroom(physical_limits, physical_key, candidate.physical_remaining)
        account_key = None
        remaining_slots = candidate.account_slots_remaining
        if candidate.account_pool is not None or remaining_slots is not None:
            if not isinstance(candidate.account_pool, str) or type(remaining_slots) is not int or remaining_slots < 0:
                raise Unverified("Invalid Foundry deployment slot snapshot")
            account_key = _pool_key(candidate.account_pool)
            if slots.setdefault(account_key, remaining_slots) != remaining_slots:
                raise Unverified("Conflicting Foundry deployment slot snapshot for one account")
        entries.append((candidate, quota_key, physical_key, account_key))

    entries.sort(key=lambda entry: entry[0].name.casefold())
    quota = {key: math.floor(value) for key, value in quota_limits.items()}
    physical = {key: math.floor(value) for key, value in physical_limits.items()}
    targets = {}
    skipped = {}
    for candidate, quota_key, physical_key, account_key in entries:
        current = candidate.current_capacity
        if not current and account_key is not None and slots[account_key] == 0:
            skipped[candidate.name] = "deployment-limit-reached"
            continue
        minimum = current or minimum_model_capacity(candidate.sku_rules)
        if minimum > MAX_MODEL_CAPACITY:
            raise Unverified("Foundry SKU minimum exceeds the ARM capacity limit")
        required = minimum - current
        if required > quota[quota_key]:
            skipped[candidate.name] = "insufficient-quota"
            continue
        if required > physical[physical_key]:
            skipped[candidate.name] = "insufficient-deployment-capacity"
            continue
        quota[quota_key] -= required
        physical[physical_key] -= required
        if not current and account_key is not None:
            slots[account_key] -= 1
        targets[candidate.name] = minimum

    for candidate, quota_key, physical_key, _ in entries:
        if candidate.can_increase and candidate.name in targets:
            current = targets[candidate.name]
            limit = min(MAX_MODEL_CAPACITY, current + min(quota[quota_key], physical[physical_key]))
            target = _highest_capacity(candidate.sku_rules, current, limit)
            increase = target - current
            quota[quota_key] -= increase
            physical[physical_key] -= increase
            targets[candidate.name] = target
    return QuotaPlan(targets, skipped)
