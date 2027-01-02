"""ダッシュボード用カタログの表示基準を合成した ARM の環境別設定で検証する。"""
from copy import deepcopy
import json
import unittest

from deployment.helpers.dashboard_capacity import apply_capacity
from tests import REPOSITORY


CATALOG = REPOSITORY / "infra/modules/monitoring/grafana"


def _catalog(name):
    return json.loads((CATALOG / name).read_text(encoding="utf-8"))


def _elements():
    """カタログからこの試験で編集するフィールドと説明パネルだけを取り出す。"""
    styles = _catalog("styles.json")["fields"]
    overview = _catalog("overview.json")
    elements = {}

    def put(panel, viz):
        spec = {"id": panel["id"], "description": panel.get("description", ""), "vizConfig": {"spec": viz}}
        elements["panel-" + str(panel["id"])] = {"kind": "Panel", "spec": spec}

    put(overview["path"][0], _catalog("canvas.json"))
    for panel in overview["summary"]:
        put(panel, {"fieldConfig": deepcopy(styles[panel["style"]])})
    for tab in ("gateway", "audit", "broker", "pii", "portal", "firewall", "apim", "hub", "vm", "sql"):
        for panel in _catalog("tabs/" + tab + ".json")["panels"]:
            put(panel, {"fieldConfig": deepcopy(styles[panel["style"]])})
            guide = panel["guide"]
            put(guide, {"options": {"content": guide["content"]}})
    return elements


def _app(low, high, cpu, memory):
    return {"properties": {"template": {
        "scale": {"minReplicas": low, "maxReplicas": high},
        "containers": [{"resources": {"cpu": cpu, "memory": memory}}],
    }}}


def _resources():
    return {
        "gateway": {"properties": {"sku": {"name": "WAF_v2"},
                                   "autoscaleConfiguration": {"minCapacity": 7, "maxCapacity": 23}}},
        "firewall": {"properties": {"sku": {"tier": "Premium"},
                                    "autoscaleConfiguration": {"minCapacity": 3, "maxCapacity": 12}}},
        "audit": _app(18, 43, 2, "4Gi"), "broker": _app(5, 11, 1, "2Gi"),
        "pii": _app(3, 15, 4, "8Gi"), "portal": _app(1, 4, 0.5, "1Gi"),
        "apim": {"sku": {"name": "Premium", "capacity": 9}, "properties": {}},
        "hub": {"sku": {"name": "Premium", "capacity": 6}, "properties": {}},
        "brokerDb": {"properties": {"currentSku": {"tier": "GeneralPurpose", "name": "GP_Gen5", "capacity": 6},
                                    "maxSizeBytes": 64 * 2**30}},
        "portalDb": {"sku": {"tier": "Basic", "name": "Basic", "capacity": 5},
                     "properties": {"maxSizeBytes": 2 * 2**30}},
        "vm": {"properties": {"hardwareProfile": {"vmSize": "Standard_D4s_v5"},
                              "storageProfile": {"osDisk": {"diskSizeGB": 256}}}},
    }


class DashboardCapacityTests(unittest.TestCase):
    def setUp(self):
        self.elements = _elements()
        self.resources = _resources()

    def panel(self, number):
        return self.elements["panel-" + str(number)]["spec"]

    def fields(self, number):
        return self.panel(number)["vizConfig"]["spec"]["fieldConfig"]["defaults"]

    def text(self, number):
        return self.panel(number)["vizConfig"]["spec"]["options"]["content"]

    def levels(self, number):
        return [entry.get("value") for entry in self.fields(number)["thresholds"]["steps"]]

    def canvas(self, name):
        overrides = self.panel(1032)["vizConfig"]["spec"]["fieldConfig"]["overrides"]
        return next(prop["value"]["steps"] for entry in overrides if entry["matcher"]["options"] == name
                    for prop in entry["properties"] if prop["id"] == "thresholds")

    def test_gateway_computation_reference_and_observed_instances_have_separate_units(self):
        apply_capacity(self.elements, self.resources)
        for number in (709, 708, 710):
            self.assertEqual(self.levels(number), [0, 70, 230])
            self.assertEqual(self.fields(number)["custom"]["axisSoftMax"], 257.6)
            self.assertIn("ComputeUnits", self.panel(number)["description"])
        self.assertEqual(self.fields(707)["custom"]["axisSoftMax"], 23)
        self.assertIn("最小 7 台・最大 23 台", self.text(715))
        self.assertIn("230", self.text(715))
        self.assertIn("InstanceId", self.text(716))
        self.assertIn("最小 7 台・最大 23 台", self.text(716))

    def test_replicas_preserve_independent_chart_summary_and_canvas_thresholds(self):
        apply_capacity(self.elements, self.resources)
        self.assertIn("監査索引", self.panel(1032)["description"])
        self.assertIn("PII マスク", self.panel(1032)["description"])
        for key, charts, summary, low, high in (
            ("監査台数", (739, 753), 984, 18, 43), ("PII台数", (755, 769), 985, 3, 15),
            ("Broker台数", (771, 785), 986, 5, 11), ("Portal台数", (904, 918), 1002, 1, 4),
        ):
            for number in charts:
                self.assertEqual(self.fields(number)["custom"]["axisSoftMax"], high)
                self.assertEqual(self.fields(number)["custom"]["thresholdsStyle"]["mode"], "dashed")
                self.assertEqual(self.levels(number), [0, low, high])
                self.assertIn(f"最小 {low} 台・最大 {high} 台", self.text(number + 1))
                self.assertIn("確認する場所", self.text(number + 1))
            self.assertEqual(self.levels(summary), [0, 0.001, low])
            self.assertEqual([s.get("value") for s in self.canvas(key)], [None, 0.001, low])
            self.assertEqual(self.canvas(key)[-1]["color"], "#CBF1DE")
        self.assertIn("0.5 vCPU・1 GiB", self.text(905))

    def test_sku_and_storage_units_follow_deployed_tiers(self):
        apply_capacity(self.elements, self.resources)
        for text in (self.text(800), self.text(810), self.panel(799)["description"], self.panel(983)["description"]):
            self.assertIn("Premium、9 ユニット", text)
            self.assertIn("15分", text)
            self.assertIn("80%", text)
        self.assertIn("Premium、6 PU", self.text(832))
        self.assertIn("6 vCore・最大 64 GiB", self.text(864))
        self.assertIn("5 DTU・最大 2 GiB", self.text(864))
        self.assertIn("Standard_D4s_v5、OS ディスク 256 GiB", self.text(937))
        self.assertIn("最小 3・最大 12 容量単位", self.text(730))
        for number in (729, 735):
            self.assertEqual(self.fields(number)["custom"]["axisSoftMax"], 12)

    def test_zero_minimum_and_fixed_replica_counts_have_no_duplicate_lines(self):
        self.resources["gateway"]["properties"]["autoscaleConfiguration"]["minCapacity"] = 0
        self.resources["portal"] = _app(0, 10, 0.5, "1Gi")
        self.resources["broker"] = _app(3, 3, 0.5, "1Gi")
        self.resources["apim"]["sku"].update(name="Developer", capacity=1)
        self.resources["hub"]["sku"].update(name="Standard", capacity=2)
        apply_capacity(self.elements, self.resources)
        self.assertEqual(self.levels(709), [0, 230])
        self.assertEqual(self.levels(904), [0, 10])
        self.assertEqual(self.canvas("Portal台数"), [{"color": "#CBF1DE"}])
        self.assertEqual(self.fields(1002)["thresholds"]["steps"], [{"color": "green", "value": 0}])
        self.assertIn("0台への縮小", self.panel(1002)["description"])
        self.assertEqual(self.levels(771), [0, 3])
        self.assertIn("3 台固定", self.text(772))
        self.assertIn("参考値", self.text(810))
        self.assertIn("対象外", self.text(800))
        self.assertIn("Standard、2 TU", self.text(832))

    def test_missing_capacity_is_not_inferred_from_the_profile_or_another_app(self):
        self.resources["gateway"]["properties"].pop("autoscaleConfiguration")
        self.resources["firewall"]["properties"].pop("autoscaleConfiguration")
        self.resources["broker"] = {"properties": {"template": {"scale": {}}}}
        for key in ("audit", "hub"):
            del self.resources[key]
        for number in (739, 753, 984, 832):
            self.elements.pop("panel-" + str(number))
        apply_capacity(self.elements, self.resources)
        for number in (707, 709, 729, 735, 771):
            self.assertNotIn("axisSoftMax", self.fields(number)["custom"])
        self.assertIn("未取得", self.text(715))
        self.assertIn("未取得", self.text(730))
        self.assertEqual(self.canvas("Broker台数"), [{"color": "#DCE3EB"}])
        self.assertEqual(self.fields(986)["thresholds"]["steps"][0]["color"], "gray")
        self.assertNotIn("監査索引", self.panel(1032)["description"])
        self.assertIn("PII マスク", self.panel(1032)["description"])
