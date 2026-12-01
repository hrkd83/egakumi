"""Verify the rehearsal plan derived from the deployed environment and profile."""

import unittest

from deployment.firewall_ca import rehearsal_policy


class RehearsalDeploymentTests(unittest.TestCase):
    def test_standard_dev_and_stg_use_fixed_intervals(self):
        for profile, days in (("dev", 3), ("stg", 7)):
            with self.subTest(profile=profile):
                trust = {"environmentName": profile, "capacityProfile": profile}
                self.assertEqual(rehearsal_policy(trust), {"intervalDays": days})

    def test_prod_and_nonmatching_environment_never_get_a_rehearsal_policy(self):
        for env, profile in (("prod", "prod"), ("prod", "dev"), ("stg", "dev"), ("dev", None)):
            with self.subTest(env=env, profile=profile):
                self.assertEqual(rehearsal_policy({"environmentName": env, "capacityProfile": profile}), {})
