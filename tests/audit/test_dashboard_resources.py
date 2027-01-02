"""合成した ARM 応答で監視先、環境別設定、読み取り専用の境界を検証する。"""
from hashlib import sha256
import threading
import unittest

from catalog.standard_apis import standard_publication_apis
from deployment.arm_response import DeploymentError
from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.dashboard_resources import DashboardResourceError, board_id, discover
from tests import REPOSITORY
from tests.support.configuration_fixtures import connection_fixture, fixture


class DashboardResourcesTests(unittest.TestCase):
    def setUp(self):
        raw = fixture()
        raw["location"] = "japaneast"
        raw["foundryLocations"].update(foundryLanguage="eastus", foundryAudio="westus3",
                                       foundryCreative="eastus", foundryWorkflow="centralus")
        raw["documentIntelligenceLocation"] = "eastus2"
        self.config = normalize_configuration(raw, base_directory=REPOSITORY / "infra/config")
        self.config["network"]["subnetPrefixes"].update(pii="192.0.2.0/26", relay="192.0.2.64/26")
        self.reads = []
        self.regions = {"di-test-egakumi": "eastus2"}
        for role in ("Language", "Audio", "Creative", "Workflow"):
            self.regions["aif-test-egakumi-" + role.lower()] = raw["foundryLocations"]["foundry" + role]
        for role in ("Language", "Audio", "Creative", "Workflow", "DocumentIntelligence"):
            location = ("eastus2" if role == "DocumentIntelligence" else raw["foundryLocations"]["foundry" + role])
            self.regions["sttestegakumi" + role[0].lower() + sha256(location.encode()).hexdigest()[:5]] = location

    def request(self, method, path):
        self.assertEqual(method, "GET")
        identifier, version = path.split("?api-version=")
        self.assertRegex(version, r"^\d{4}-\d{2}-\d{2}(-preview)?$")
        self.reads.append(identifier)
        group, resource = identifier.split("/providers/")
        kind, name = resource.rsplit("/", 1)
        props = {"provisioningState": "Succeeded"}
        body = {"id": identifier, "name": name, "type": kind, "properties": props,
                "location": self.regions.get(name, "Japan East"),
                "tags": {"azd-product": "egakumi", "azd-env-name": "test", "module": group.rsplit("-", 1)[1]}}
        if kind == "Microsoft.Sql/servers/sql-test-egakumi/databases":
            body.update(type="Microsoft.Sql/servers/databases", properties={"status": "Online"})
        elif kind == "Microsoft.Network/applicationGateways":
            props["autoscaleConfiguration"] = {"minCapacity": 6, "maxCapacity": 23}
        elif kind == "Microsoft.App/containerApps":
            props["template"] = {"scale": {"minReplicas": 3, "maxReplicas": 17}}
            if name.endswith("-portal"):
                props["template"]["containers"] = [
                    {"name": "portal", "image": "crtestegakumiapp.azurecr.io/portal@sha256:" + "a" * 64}]
        elif kind == "Microsoft.ApiManagement/service":
            body["sku"] = {"name": "Premium", "capacity": 7}
        return {"statusCode": 200, "body": body}

    def test_reads_current_arm_settings_for_each_resource_once(self):
        resources = discover(self.config, self)
        self.assertEqual(len(resources), 37)
        self.assertCountEqual(self.reads, {r["id"] for r in resources.values()})
        self.assertEqual(board_id(self.config), resources["board"]["id"])
        self.assertTrue(board_id(self.config).endswith(
            "/rg-test-egakumi-monitor/providers/Microsoft.Dashboard/dashboards/dash-test-egakumi-health"))
        self.assertEqual(resources["apim"]["name"], "apim-test-egakumi-abc123")
        self.assertEqual(resources["apim"]["sku"], {"name": "Premium", "capacity": 7})
        self.assertEqual(resources["gateway"]["properties"]["autoscaleConfiguration"],
                         {"minCapacity": 6, "maxCapacity": 23})
        for key, suffix in (("broker", "credentials"), ("portal", "portal"), ("pii", "pii"), ("audit", "audit")):
            self.assertEqual(resources[key]["name"], "ca-test-egakumi-" + suffix)
            self.assertEqual(resources[key]["properties"]["template"]["scale"], {"minReplicas": 3, "maxReplicas": 17})
        for key, suffix in (("brokerDb", "credentials"), ("portalDb", "portal")):
            self.assertTrue(resources[key]["id"].endswith(
                "/Microsoft.Sql/servers/sql-test-egakumi/databases/sqldb-test-egakumi-" + suffix))
        for key, suffix in (("auditEnv", "audit-index"), ("certEnv", "certificate"), ("firewallEnv", "firewall-ca")):
            self.assertEqual(resources[key]["name"], "cae-test-egakumi-" + suffix)
        for key in ("auditEnv", "hub", "workspace", "collectPlatform"):
            self.assertIn("/rg-test-egakumi-monitor/", resources[key]["id"])
        for role in ("Language", "Audio", "Creative", "Workflow", "DocumentIntelligence"):
            account = "documentIntelligence" if role == "DocumentIntelligence" else "foundry" + role
            self.assertEqual(resources[account]["location"], resources["collect" + role]["location"])
        self.assertNotEqual(resources["collectLanguage"]["id"], resources["collectCreative"]["id"])

    def test_audit_is_optional_and_pii_is_always_monitored(self):
        self.config["network"]["subnetPrefixes"].pop("relay")
        resources = discover(self.config, self)
        self.assertIn("pii", resources)
        self.assertIn("cosmos", resources)
        self.assertIn("collectPlatform", resources)
        for key in ("audit", "hub", "auditEnv"):
            self.assertNotIn(key, resources)
        self.assertEqual(len(self.reads), 34)

    def test_missing_pii_subnet_stops_before_arm_requests(self):
        self.config["network"]["subnetPrefixes"].pop("pii")
        with self.assertRaisesRegex(DashboardResourceError, "pii サブネット"):
            discover(self.config, self)
        self.assertFalse(self.reads)

    def test_pii_app_is_required_for_standard_and_explicit_apis(self):
        original = self.request

        def read(method, path):
            result = original(method, path)
            if result["body"]["name"] == "ca-test-egakumi-pii":
                return {"statusCode": 404, "body": {"error": {"code": "ContainerAppNotFound"}}}
            return result

        self.request = read
        standard = standard_publication_apis([], [])
        self.assertTrue(any(op.get("piiMasking") == "responses" for api in standard for op in api["operations"]))
        custom = connection_fixture()["apiDefinitions"]
        for websocket, apis in ((False, []), (False, standard), (True, custom), (False, custom)):
            with self.subTest(websocket=websocket, explicit=bool(apis)), self.assertRaisesRegex(
                    DashboardResourceError, "pii.*第15章"):
                self.config["gateway"]["responsesWebSocketEnabled"] = websocket
                self.config["apiDefinitions"] = apis
                discover(self.config, self)

    def test_infrastructure_sample_and_unrelated_images_do_not_count_as_deployed_portal(self):
        original = self.request
        for image in ("mcr.microsoft.com/k8se/quickstart:latest", "another.azurecr.io/portal@sha256:" + "a" * 64,
                      "crtestegakumiapp.azurecr.io/portal:latest"):
            def read(method, path):
                result = original(method, path)
                if result["body"]["name"] == "ca-test-egakumi-portal":
                    result["body"]["properties"]["template"]["containers"][0]["image"] = image
                return result

            with self.subTest(image=image), self.assertRaisesRegex(DeploymentError, "Portal"):
                self.request = read
                discover(self.config, self)

    def test_unverified_or_missing_targets_stop_discovery_without_echoing_response(self):
        original = self.request
        for target, change in (
            ("dash-", {"id": "/another"}), ("agw-", {"name": "another"}), ("afw-", {"type": "another"}),
            ("kv-", {"tags": None}), ("ca-", {"tags": {"azd-product": "egakumi", "module": "svc", "azd-env-name": "other"}}),
            ("evhns-", {"tags": {"azd-product": "egakumi", "module": "svc", "azd-env-name": "test"}}),
            ("aif-", {"location": "japaneast"}), ("sttestegakumid", {"location": "japaneast"}),
            ("sqldb-", {"properties": {"status": "Offline"}}), ("cae-", {"properties": {"provisioningState": "Failed"}}),
            ("agw-", {"properties": {}}), ("dash-", 404), ("ca-", 403),
        ):
            def read(method, path):
                result = original(method, path)
                if result["body"]["name"].startswith(target):
                    if isinstance(change, int):
                        return {"statusCode": change, "body": {"message": "synthetic-private-text"}}
                    result["body"].update(change, other="synthetic-private-text")
                return result

            with self.subTest(target=target, change=change), self.assertRaises(DeploymentError) as raised:
                self.request = read
                discover(self.config, self)
            self.assertNotIn("synthetic-private-text", str(raised.exception))

    def test_independent_gets_can_overlap_for_a_concurrent_transport(self):
        baseline = discover(self.config, self)
        original = self.request
        self.reads.clear()
        self.supports_concurrent_reads = True
        barrier = threading.Barrier(2, timeout=5)

        def read(method, path):
            if any(path.startswith(baseline[key]["id"] + "?") for key in ("board", "gateway")):
                barrier.wait()
            return original(method, path)

        self.request = read
        self.assertEqual(discover(self.config, self), baseline)
        self.assertEqual(len(self.reads), len(baseline))

    def test_cli_can_name_the_failed_dependency_without_exposing_transport_details(self):
        original = self.request
        for target, status, message in (("dash-", 404, "board.*第5章"), ("ca-test-egakumi-credentials", 404, "broker.*第15章"),
                                        ("ca-test-egakumi-portal", 404, "portal.*第16章"), ("agw-", 403, "gateway.*読み取り権限"),
                                        ("evhns-", 500, "hub.*失敗"), ("cae-", None, "certEnv.*接続")):
            def read(method, path):
                result = original(method, path)
                if result["body"]["name"].startswith(target):
                    if status is None:
                        raise DeploymentError("synthetic-private-text")
                    return {"statusCode": status, "body": {"message": "synthetic-private-text"}}
                return result

            with self.subTest(target=target), self.assertRaisesRegex(DashboardResourceError, message) as raised:
                self.request = read
                discover(self.config, self)
            self.assertNotIn("synthetic-private-text", str(raised.exception))
