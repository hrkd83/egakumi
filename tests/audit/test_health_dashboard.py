"""第5章の配備範囲と、第17章へ渡す監視情報をコンパイル後の ARM で検証する。"""
import unittest

from tests.support.bicep_helpers import compile_bicep, template_resources


def dashboard_resources(template):
    """入れ子のモジュールも含めて、増分配備で書き込むダッシュボード関連資源を列挙する。"""
    for resource in template_resources(template):
        if resource.get("existing"):
            continue
        if resource["type"].lower().startswith("microsoft.dashboard/"):
            yield resource
        if resource["type"] == "Microsoft.Resources/deployments":
            yield from dashboard_resources(resource["properties"]["template"])


class HealthDashboardDeploymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = compile_bicep("infra/main.bicep")
        cls.ingress = compile_bicep("infra/modules/ingress/public-ingress.bicep")

    def test_core_exports_the_monitoring_scope_and_dashboard_inputs(self):
        plan = self.core["outputs"]["ingressMonitoringPlan"]["value"]
        self.assertIn("'resourceGroup', format('rg-{0}-monitor', variables('stem'))", plan)
        self.assertIn("'tags', variables('moduleTags').monitor", plan)
        self.assertIn("'resourceStem', variables('stem')", plan)
        self.assertIn("'location', variables('location')", plan)

    def test_ingress_deploys_the_parent_in_the_monitoring_group(self):
        module, = [m for m in template_resources(self.ingress) if "resource-health" in m["name"]]
        self.assertEqual(module["resourceGroup"], "[parameters('ingressMonitoringPlan').resourceGroup]")
        props = module["properties"]
        self.assertEqual(props["mode"], "Incremental")
        self.assertEqual(props["parameters"], {
            key: {"value": f"[parameters('ingressMonitoringPlan').{key}]"}
            for key in ("location", "resourceStem", "tags")
        })
        board, = template_resources(props["template"])
        self.assertEqual(board["type"], "Microsoft.Dashboard/dashboards")
        self.assertEqual(board["apiVersion"], "2025-09-01-preview")
        self.assertEqual(board["name"], "[format('dash-{0}-health', parameters('resourceStem'))]")
        self.assertEqual(board["location"], "[parameters('location')]")
        self.assertEqual(board["tags"], "[parameters('tags')]")
        self.assertEqual(board["properties"], {})

        # 第17章が管理する子リソースは、基盤と公開入口のどちらの再配備でも保持する。
        deployed = [*dashboard_resources(self.core), *dashboard_resources(self.ingress)]
        self.assertEqual(deployed, [board])
