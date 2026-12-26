"""証明書の正常通知に使う ID とログ読み取り権限の配備順序を確認する。"""

import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep


def resources_in(template):
    resources = template["resources"]
    return resources.values() if isinstance(resources, dict) else resources


def deployment(template, name_suffix):
    nested, = [resource for resource in resources_in(template)
               if resource["type"] == "Microsoft.Resources/deployments"
               and name_suffix in resource["name"]]
    return nested


class CertificateNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = compile_bicep("infra/main.bicep")
        cls.firewall = compile_bicep("infra/modules/firewall-ca/runtime.bicep")

    def test_monitoring_prepares_dedicated_identities_and_workspace_grants_before_core(self):
        identities = deployment(self.core, "{0}-cert-notification-identities'")
        monitoring = deployment(self.core, "{0}-monitoring'")
        tls = deployment(self.core, "{0}-tls-notifications'")

        self.assertNotIn("condition", identities)
        self.assertNotIn("condition", monitoring)
        self.assertEqual(identities["resourceGroup"], "[format('rg-{0}-id', variables('stem'))]")
        self.assertEqual(
            {resource["name"] for resource in resources_in(identities["properties"]["template"])},
            {"[format('id-{0}-tls-alert', parameters('resourceStem'))]",
             "[format('id-{0}-ca-alert', parameters('resourceStem'))]"},
        )
        self.assertTrue(any("-cert-notification-identities'" in entry for entry in monitoring["dependsOn"]))
        self.assertIn(".outputs.principalIds.value", monitoring["properties"]["parameters"]
                      ["certificateNotificationPrincipalIds"]["value"])
        self.assertTrue(any("{0}-monitoring'" in entry for entry in tls["dependsOn"]))
        self.assertIn(".outputs.tlsAlertIdentityId.value", tls["properties"]["parameters"]
                      ["notificationIdentityId"]["value"])

        template = monitoring["properties"]["template"]
        grant = template["resources"]["certificateNotificationReaders"]
        self.assertEqual(grant["type"], "Microsoft.Authorization/roleAssignments")
        self.assertEqual(grant["scope"], "[resourceId('Microsoft.OperationalInsights/workspaces', "
                         "format('log-{0}', parameters('resourceStem')))]")
        expected_principal_id = "[parameters('certificateNotificationPrincipalIds')[copyIndex()]]"
        self.assertEqual(grant["properties"], {
            "principalId": expected_principal_id,
            "principalType": "ServicePrincipal",
            "roleDefinitionId": "[variables('certificateNotificationReaderRoleId')]",
            "conditionVersion": "2.0",
            "condition": "(!(ActionMatches{'Microsoft.OperationalInsights/workspaces/tables/data/read'})) OR "
                         "(@Resource[Microsoft.OperationalInsights/workspaces/tables:name] StringEquals "
                         "'ContainerAppConsoleLogs')",
        })
        self.assertEqual(template["variables"]["certificateNotificationReaderRoleId"],
                         "[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', "
                         "'3b03c2da-16b3-4a49-8834-0f8130efdd3b')]")

    def test_scheduled_jobs_pass_lowercase_root_rotation_flag_to_worker(self):
        jobs, = [r for r in resources_in(self.firewall)
                 if r['type'] == 'Microsoft.App/jobs' and 'copy' in r]
        container, = jobs['properties']['template']['containers']
        self.assertEqual(self.firewall['outputs']['rootRotationActive']['value'], "[variables('rotateRoot')]")
        self.assertIn("createObject('name', 'EGAKUMI_CA_ROOT_ROTATION', 'value', "
                      "if(variables('rotateRoot'), 'true', 'false'))", container['env'])

    def test_both_normal_alerts_attach_only_their_notification_identity(self):
        tls = deployment(self.core, "{0}-tls-notifications'")
        firewall_monitoring = deployment(self.firewall, "{0}-firewall-ca-monitor'")
        firewall_monitoring_properties = firewall_monitoring["properties"]
        firewall_identity = firewall_monitoring_properties["parameters"]["notificationIdentityId"]["value"]
        self.assertIn("parameters('idResourceGroup')", firewall_identity)
        self.assertIn("format('id-{0}-ca-alert'", firewall_identity)
        firewall = deployment(firewall_monitoring_properties["template"], "{0}-ca-notifications'")
        self.assertEqual(firewall["properties"]["parameters"]["notificationIdentityId"]["value"],
                         "[parameters('notificationIdentityId')]")

        for module in (tls, firewall):
            with self.subTest(name=module["name"]):
                alert, = resources_in(module["properties"]["template"])
                self.assertEqual(alert["kind"], "SimpleLogAlert")
                self.assertIs(alert["properties"]["enabled"], True)
                self.assertEqual(alert["identity"], {
                    "type": "UserAssigned",
                    "userAssignedIdentities": {"[format('{0}', parameters('notificationIdentityId'))]": {}},
                })
                self.assertEqual(alert["properties"]["scopes"],
                                 ["[resourceId('Microsoft.OperationalInsights/workspaces', "
                                  "parameters('workspaceName'))]"])
                self.assertNotIn("skipQueryValidation", alert["properties"])

    def test_incremental_deployment_honors_individual_tls_and_ca_routes(self):
        tls = deployment(self.core, "{0}-tls-notifications'")
        monitor = deployment(self.firewall, "{0}-firewall-ca-monitor'")
        self.assertEqual(monitor["properties"]["parameters"]["existingAlertRoutes"]["value"],
                         "[parameters('existingAlertRoutes')]")
        rules = monitor["properties"]["template"]
        normal = deployment(rules, "{0}-ca-notifications'")
        failure = next(r for r in resources_in(rules) if r["type"].endswith("/scheduledQueryRules"))
        reader = next(r for r in resources_in(rules) if r["type"].endswith("/roleAssignments"))
        for key in ("public-tls-normal", "firewall-ca-normal", "firewall-ca-execution", "other"):
            saved = ["la-fixture-" + key]
            cache = {"deployCore": True, "stem": "fixture", "existingAlertRoutes": saved}
            self.assertEqual(PolicyExpression(tls["condition"], self.core["variables"], cache).evaluate({}),
                             key != "public-tls-normal")
            for resource, suffix in ((normal, "firewall-ca-normal"), (failure, "firewall-ca-execution"),
                                     (reader, "firewall-ca-execution")):
                params = {"resourceStem": "fixture", "existingAlertRoutes": saved}
                self.assertEqual(PolicyExpression(resource["condition"], rules["variables"]).evaluate(params),
                                 key != suffix)

    def test_normal_maintenance_and_failure_records_are_kept_without_standard_mail(self):
        tls = deployment(self.core, "{0}-tls-notifications'")
        self.assertTrue(any("-notification-domain'" in ref for ref in tls["dependsOn"]))
        self.assertIn("'notificationLive', equals(variables('notificationPhase'), 'live')",
                      self.core["outputs"]["ingressMonitoringPlan"]["value"])
        monitor = deployment(self.firewall, "{0}-firewall-ca-monitor'")
        self.assertEqual(monitor["condition"], "[not(variables('isBootstrap'))]")
        rules = monitor["properties"]["template"]
        normal = deployment(rules, "{0}-ca-notifications'")
        for module in (tls, normal):
            alert, = resources_in(module["properties"]["template"])
            self.assertEqual(alert["properties"]["actions"], {"actionGroups": []})
            self.assertIs(alert["properties"]["enabled"], True)
        alert, = [r for r in resources_in(rules) if r["type"].endswith("/scheduledQueryRules")]
        props = alert["properties"]
        self.assertTrue(props["enabled"])
        self.assertEqual(props["actions"], {"actionGroups": []})
        query = PolicyExpression(props["criteria"]["allOf"][0]["query"], rules["variables"]).evaluate({
            "environmentResourceId": "fixture-ca",
            "scheduledJobNames": {"scheduler": "fixture-scheduler", "issuer": "fixture-issuer"},
        })
        for clause in ('ContainerAppSystemLogs', 'fixture-scheduler', 'fixture-issuer',
                       '_ResourceId =~ "fixture-ca"', '"BackOff"', '"Unhealthy"',
                       "ContainerAppConsoleLogs", "Firewall CA execution failed.", "Firewall CA root expires"):
            self.assertIn(clause, query)
