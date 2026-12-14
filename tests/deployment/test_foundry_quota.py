"""Exercise Foundry capacity allocation with synthetic, shared quota snapshots."""

from dataclasses import replace
import unittest

from scripts.deployment.helpers.capacity import Unverified
from scripts.deployment.helpers.foundry_quota import QuotaCandidate, plan_max_capacities


def candidate(name: str, **overrides) -> QuotaCandidate:
    data = QuotaCandidate(name, "inference-pool", 10, ("region", "model", "version", "sku"), 10,
                          {"minimum": 2, "maximum": 20, "step": 1})
    return replace(data, **overrides)


class FoundryQuotaTests(unittest.TestCase):
    def test_reserves_new_minimum_before_existing_take_surplus(self):
        old = candidate("a-existing", current_capacity=5)
        new = candidate("z-new", can_increase=False)
        plan = plan_max_capacities([old, new])
        self.assertEqual(plan.targets, {"a-existing": 13, "z-new": 2})
        self.assertEqual(plan.skipped, {})
        self.assertEqual(plan_max_capacities([old, new]), plan_max_capacities([new, old]))

    def test_quota_names_are_case_insensitive_and_only_debited_once(self):
        first = candidate("alpha", quota_pool="INFERENCE-POOL", physical_pool="alpha-physical", current_capacity=4)
        second = candidate("beta", physical_pool="beta-physical", current_capacity=8)
        self.assertEqual(plan_max_capacities([first, second]).targets, {"alpha": 14, "beta": 8})

    def test_shared_deployable_capacity_is_debited_across_quota_pools(self):
        first = candidate("alpha", quota_pool="alpha-quota", physical_remaining=5)
        second = candidate("beta", quota_pool="beta-quota", physical_remaining=5)
        self.assertEqual(plan_max_capacities([first, second]).targets, {"alpha": 3, "beta": 2})

    def test_applies_model_specific_units_and_respects_allowed_values(self):
        lattice = candidate("stepped", quota_remaining=10.9, current_capacity=3, physical_remaining=8.9,
                            sku_rules={"minimum": 3, "maximum": 10, "step": 2})
        listed = candidate("listed", quota_pool="listed", physical_pool="listed", physical_remaining=8.9,
                           sku_rules={"minimum": 1, "step": 2, "allowedValues": [4, 7, 9, 12]})
        self.assertEqual(plan_max_capacities([lattice, listed]).targets, {"listed": 7, "stepped": 9})

    def test_keeps_existing_allocations_and_ineligible_new_models(self):
        old = candidate("old", current_capacity=8, can_increase=False)
        below_old = candidate("variant", current_capacity=12, sku_rules={"maximum": 10})
        new = candidate("new", can_increase=False)
        self.assertEqual(plan_max_capacities([old, below_old, new]).targets, {"new": 2, "old": 8, "variant": 12})

    def test_existing_capacity_is_not_charged_twice_and_needs_no_extra_headroom(self):
        old = candidate("old", current_capacity=8, quota_remaining=0, physical_remaining=0)
        self.assertEqual(plan_max_capacities([old]).targets, {"old": 8})

    def test_conflicting_headroom_for_the_same_pool_is_rejected(self):
        for field in ("quota_remaining", "physical_remaining"):
            with self.subTest(field=field), self.assertRaises(Unverified):
                plan_max_capacities([candidate("one"), candidate("two", **{field: 9})])

    def test_invalid_candidates_and_ambiguous_capacity_steps_are_rejected(self):
        for row in (candidate("one", quota_remaining=float("nan")), candidate("one", physical_remaining=True),
                    candidate("one", current_capacity=-1), candidate("one", quota_pool=()),
                    candidate("one", current_capacity=3, sku_rules={"step": 3})):
            with self.subTest(row=row), self.assertRaises(Unverified):
                plan_max_capacities([row])
        with self.assertRaises(Unverified):
            plan_max_capacities([candidate("ONE"), candidate("one")])

    def test_admits_new_minimums_in_name_order_and_skips_shortfalls(self):
        for field, reason in (("quota_remaining", "insufficient-quota"),
                              ("physical_remaining", "insufficient-deployment-capacity")):
            with self.subTest(field=field):
                plan = plan_max_capacities([candidate("two", **{field: 3}), candidate("one", **{field: 3}),
                                            candidate("existing", current_capacity=4, can_increase=False, **{field: 3})])
                self.assertEqual(plan.targets, {"existing": 4, "one": 3})
                self.assertEqual(plan.skipped, {"two": reason})

    def test_skipped_new_deployments_do_not_debit_the_other_pool(self):
        for pool in ("quota", "physical"):
            with self.subTest(pool=pool):
                blocked = candidate("alpha", **{pool + "_pool": "limited", pool + "_remaining": 1})
                ready = candidate("beta", **{pool + "_pool": "available", pool + "_remaining": 10})
                plan = plan_max_capacities([ready, blocked])
                self.assertEqual(plan.targets, {"beta": 10})
                self.assertEqual(set(plan.skipped), {"alpha"})

    def test_account_slot_budget_admits_only_new_deployments(self):
        first = candidate("alpha", account_pool="ACCOUNT", account_slots_remaining=1, can_increase=False)
        skipped = candidate("beta", account_pool="account", account_slots_remaining=1, can_increase=False)
        other = candidate("gamma", account_pool="other", account_slots_remaining=1, can_increase=False)
        existing = candidate("existing", account_pool="account", account_slots_remaining=1, current_capacity=7)
        plan = plan_max_capacities([skipped, other, first, existing])
        self.assertEqual(plan.targets, {"alpha": 2, "existing": 13, "gamma": 2})
        self.assertEqual(plan.skipped, {"beta": "deployment-limit-reached"})

    def test_existing_can_grow_with_no_account_slots_remaining(self):
        existing = candidate("existing", account_pool="account", account_slots_remaining=0, current_capacity=7)
        new = candidate("new", account_pool="account", account_slots_remaining=0)
        plan = plan_max_capacities([existing, new])
        self.assertEqual(plan.targets, {"existing": 17})
        self.assertEqual(plan.skipped, {"new": "deployment-limit-reached"})

    def test_conflicting_or_incomplete_account_slot_snapshots_are_rejected(self):
        with self.assertRaises(Unverified):
            plan_max_capacities([candidate("one", account_pool="account", account_slots_remaining=1),
                                 candidate("two", account_pool="ACCOUNT", account_slots_remaining=2)])
        for settings in ({"account_pool": "account"}, {"account_slots_remaining": 2},
                         {"account_pool": "account", "account_slots_remaining": -1}):
            with self.subTest(settings=settings), self.assertRaises(Unverified):
                plan_max_capacities([candidate("one", **settings)])

    def test_target_fits_the_arm_capacity_integer(self):
        row = candidate("model", quota_remaining=3_000_000_000, physical_remaining=3_000_000_000, sku_rules={})
        self.assertEqual(plan_max_capacities([row]).targets, {"model": 2_147_483_647})


if __name__ == "__main__":
    unittest.main()
