"""共有基盤・公開入口・CA・通知基盤で検知を継続し、通知経路を一つに限定する。"""

import unittest

from tests.support.bicep_helpers import compile_bicep, template_resources


def deployed_resources(template):
    for resource in template_resources(template):
        if resource.get("existing"):
            continue
        if resource["type"] == "Microsoft.Resources/deployments":
            yield from deployed_resources(resource["properties"]["template"])
        else:
            yield resource


class NotificationDeliveryTests(unittest.TestCase):
    def test_alert_sources_are_record_only_and_email_flows_through_the_private_sender(self):
        metric = "Microsoft.Insights/metricAlerts"
        log = "Microsoft.Insights/scheduledQueryRules"
        activity = "Microsoft.Insights/activityLogAlerts"
        for path, expected in (
            ("infra/main.bicep", {log}),
            ("infra/modules/ingress/public-ingress.bicep", {metric, log, activity}),
            ("infra/modules/firewall-ca/runtime.bicep", {log}),
            ("infra/modules/monitoring/notification-runtime.bicep", {log}),
        ):
            with self.subTest(path=path):
                resources = list(deployed_resources(compile_bicep(path)))
                kinds = set()
                for resource in resources:
                    kind = resource["type"]
                    if kind in (metric, log, activity):
                        kinds.add(kind)
                        props = resource["properties"]
                        self.assertTrue(props["scopes"])
                        self.assertEqual(props["actions"], [] if kind == metric else {"actionGroups": []})
                    if kind == "Microsoft.Insights/actionGroups":
                        self.assertFalse(resource["properties"]["enabled"])
                self.assertEqual(kinds, expected)
