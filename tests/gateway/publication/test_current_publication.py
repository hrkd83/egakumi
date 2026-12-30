"""通常公開では現行生成元、Azure の実物と管理範囲だけを使う。"""
import base64
import copy
from contextlib import ExitStack
import json
import unittest
from unittest import mock
from xml.etree import ElementTree as ET

from tests.gateway.publication import test_entra_named_value_publication as named
from tests.gateway.publication import test_publication_source_generation as split
from tests.gateway.publication import test_entra_publication as fixtures
import current_publication as current
import entra_publication as graph


class CurrentPublicationTests(unittest.TestCase):
    def setUp(self):
        self.controller = split.SplitPublicationOrderingTests("runTest")
        self.base, self.plan, self.auth, self.transport = self.controller.setup_split()
        self.apim = self.plan["apimId"]
        self.checkpoints = []
        self.plans = []

    def run_plan(self, callback=None):
        return self.controller.execute(self.base, self.plan, self.auth, self.transport, self.checkpoints,
                                       on_plan=callback or self.plans.append)

    def start(self):
        self.run_plan()
        self.assertIn("/apis/sample", self.plans[0]["create"])
        self.assertIn("/policies/policy", self.plans[0]["update"])
        self.auth.update(previousValue=self.auth["value"], previousEntra=self.plan["entraAuthentication"], changed=False)
        self.transport.calls.clear()
        self.plans.clear()

    def writes(self):
        return [(method, rid) for method, rid, *_ in self.transport.calls if method in ("PUT", "DELETE")
                and rid.startswith(self.apim + "/")]

    def mutations(self, method, rid, body, headers):
        if method == "PUT" and rid.startswith(self.apim + "/policyFragments/"):
            self.assertEqual(headers, {"If-Match": self.transport.inventory[rid]["body"]["etag"]})
            self.transport.refresh(rid, body["properties"])
            return self.transport.inventory[rid]
        if method == "DELETE" and rid.startswith(self.apim + "/apis/"):
            self.assertEqual(headers, {"If-Match": self.transport.inventory[rid]["body"]["etag"]})
            del self.transport.inventory[rid]
            parent = rid.rsplit("/", 1)[0]
            self.transport.refresh(parent, value=[row for row in self.transport.inventory[parent]["body"]["value"]
                                                  if row["id"] != rid])
            return {"statusCode": 204}
        return None

    def test_no_checkpoint_or_unrelated_old_record_does_not_change_current_api(self):
        self.start()
        self.transport.inventory.pop(self.plan["deploymentId"])
        self.run_plan()
        self.assertEqual(self.writes(), [])
        self.base.state["apiPublicationSourceCheckpoint"] = {"schemaVersion": -1, "source": "stale"}
        self.transport.refresh(self.plan["deploymentId"], {"provisioningState": "Succeeded",
            "outputs": {"publishedApiResourceIds": {"value": ["irrelevant"]}}})
        self.run_plan()
        self.assertEqual(self.plans, [{"create": [], "update": [], "delete": []}] * 2)
        self.assertEqual(self.writes(), [])

    def test_websocket_and_its_handshake_are_unchanged_during_common_policy_update(self):
        source = self.transport.source
        api = next(item for item in source["apis"] if item["name"] == "sample")
        api["properties"].update(type="websocket", protocols=["ws", "wss"], serviceUrl="wss://speech.example.com")
        api["operations"] = ["onHandshake"]
        source["apiChildren"] = [item for item in source["apiChildren"] if "/sample/" not in item["suffix"]]
        source["policies"] = [item for item in source["policies"] if "/sample/" not in item["suffix"]]
        source["policies"].append({"suffix": "/apis/sample/operations/onHandshake/policies/policy",
                                    "value": graph.OPEN_PRODUCT_POLICY})
        self.base.template["outputs"]["entraPublicationSource"]["value"] = copy.deepcopy(source)
        self.start()
        self.auth.update(value=fixtures.xml("updated"), changed=True)
        before = self.transport.members.copy()
        self.run_plan()
        self.assertEqual(self.writes(), [("PUT", self.transport.global_id)])
        self.assertEqual(self.transport.members, before)

    def test_dedicated_socket_outside_the_public_api_list_survives_gateway_updates(self):
        from tests.deployment import test_pii_routing as routing

        self.start()
        relay = routing.CurrentRouting()
        relay.setUp()
        relay.socket(relay.publish())
        for suffix, item in relay.entries.items():
            if not suffix.startswith((routing.WS, routing.PRODUCT)):
                continue
            rid = self.apim + suffix
            if isinstance(item, list):
                rows = [{"id": self.apim + entry} if isinstance(entry, str) else entry for entry in item]
                self.transport.refresh(rid, value=rows)
            else:
                self.transport.refresh(rid, {"value": item} if isinstance(item, str) else item)
        self.transport.inventory[self.apim + "/apis"]["body"]["value"].append({"id": self.apim + routing.WS})
        self.auth.update(value=fixtures.xml("replacement"), changed=True)
        self.run_plan()
        self.assertEqual(self.writes(), [("PUT", self.transport.global_id)])

    def test_azure_monitor_equivalent_decimal_sampling_only_preserves_strict_privacy_checks(self):
        target = {"sampling": {"samplingType": "fixed", "percentage": 100}, "logClientIp": False,
                  "largeLanguageModel": {"logs": "disabled"},
                  "frontend": {"request": {"body": {"bytes": 0},
                                           "dataMasking": {"queryParams": [{"mode": "Hide", "value": "*"}]}}}}
        actual = copy.deepcopy(target)
        actual.update(a2a=None, mcp=None, tags=None)
        actual["sampling"]["percentage"] = 100.0
        actual["frontend"]["request"]["body"]["sampling"] = None
        actual["largeLanguageModel"].update(requests=None, responses=None)
        for parent in (self.apim, self.apim + "/apis/sample"):
            rid = parent + "/diagnostics/azuremonitor"
            self.assertTrue(current._matches(rid, actual, target))
            self.assertIs(type(actual["sampling"]["percentage"]), float)
            for value in (99.5, "100", True, None):
                changed = copy.deepcopy(actual)
                changed["sampling"]["percentage"] = value
                self.assertFalse(current._matches(rid, changed, target))
            for value in (0.0, True, 1):
                changed = copy.deepcopy(actual)
                changed["frontend"]["request"]["body"]["bytes"] = value
                self.assertFalse(current._matches(rid, changed, target))
            changed = copy.deepcopy(actual)
            changed["frontend"]["request"]["dataMasking"]["queryParams"] = []
            self.assertFalse(current._matches(rid, changed, target))
            self.assertFalse(current._matches(parent + "/diagnostics/manual", actual, target))

    def test_if_match_failure_does_not_fall_back_to_unconditional_write(self):
        self.start()
        retired = self.add_obsolete()
        def precondition_failed(method, rid, body, headers):
            if method == "DELETE":
                self.assertEqual(headers, {"If-Match": self.transport.inventory[rid]["body"]["etag"]})
                return {"statusCode": 412, "body": {}, "headers": {}}
            return None
        self.transport.hook = precondition_failed
        with self.assertRaises(named.publish.DeploymentError):
            self.run_plan()
        self.assertEqual(self.writes(), [("DELETE", retired)])
        self.assertIn(retired, self.transport.inventory)

    def test_plan_only_uses_checkpoint_for_explicit_resume(self):
        base, plan, *_ = named.configured()
        base.state["apiPublicationSourceCheckpoint"] = {"schemaVersion": -1}
        self.assertEqual(named.publish.prepare_plan(base.config, base.state), plan)
        with self.assertRaises(ValueError):
            named.publish.prepare_plan(base.config, base.state, resume=True)

    def test_preview_returns_relative_paths_and_stops_before_firewall_and_api_changes(self):
        self.start()
        self.auth.update(value=fixtures.xml("replacement"), changed=True)
        before = copy.deepcopy(self.transport.inventory)
        with ExitStack() as stack:
            for name, value in (("prepare_plan", self.plan), ("verify_common_authentication", self.auth),
                                ("verify_subscription_products", None), ("verify_credential_login", None),
                                ("verify_websocket_diagnostics", None), ("merge_firewall", ({}, True, '"before"'))):
                stack.enter_context(mock.patch.object(named.publish, name, return_value=value))
            result = named.publish.preview_plan(self.base.config, self.base.state, self.plan, self.base.template,
                                                self.transport, sleep=lambda _: None)
        self.assertEqual(result, {"create": [], "update": ["/policies/policy"], "delete": []})
        self.assertEqual(before, self.transport.inventory)
        self.assertTrue(all(method in ("GET", "POST") for method, *_ in self.transport.calls))

    def test_shared_policy_update_and_concurrent_change_do_not_republish_apis(self):
        suffix = "/policyFragments/core-synthetic-authentication"
        rid = self.apim + suffix
        xml = '<fragment><set-variable name="audit" value="current" /></fragment>'
        self.transport.source["policies"].append({"suffix": suffix, "value": xml})
        self.base.template["outputs"]["entraPublicationSource"]["value"] = copy.deepcopy(self.transport.source)
        self.start()
        self.transport.hook = self.mutations
        self.transport.refresh(rid, {"value": xml.replace("current", "manual")})
        def change(plan):
            self.assertEqual(plan, {"create": [], "update": [suffix], "delete": []})
            self.transport.refresh(rid, {"value": xml.replace("current", "other")})
        with self.assertRaisesRegex(ValueError, "drifted"):
            self.run_plan(change)
        self.assertEqual(self.writes(), [])
        members = self.transport.members.copy()
        self.run_plan()
        self.assertEqual(self.writes(), [("PUT", rid)])
        self.assertEqual(self.transport.members, members)
        self.transport.calls.clear()
        self.run_plan()
        self.assertEqual(self.writes(), [])

    def test_previous_authentication_body_is_compared_to_current_material(self):
        _, plan, inventory, _, xml, _ = named.checkpoint_fixture()
        global_id = plan["apimId"] + "/policies/policy"
        inventory[global_id]["body"]["properties"]["value"] = xml
        for name in named.render_common_authentication_fragments(entra_enabled=True):
            item = inventory[plan["apimId"] + "/policyFragments/" + name]["body"]["properties"]
            item["value"] = item["value"].replace("</fragment>", '<set-variable name="old" value="1" /></fragment>')
        actual = named.publish.verify_common_authentication(plan, fixtures.SyntheticTransport(inventory), reconcile=True)
        self.assertFalse(actual["changed"])
        self.assertEqual(actual["previousEntra"], plan["entraAuthentication"])
        self.assertTrue(all('name="old"' in item for item in actual["previousFragments"].values()))

    def add_obsolete(self):
        name = "retired"
        api = self.apim + "/apis/" + name
        self.transport.refresh(api, {"type": "http", "subscriptionRequired": True, "displayName": name})
        self.transport.inventory[self.apim + "/apis"]["body"]["value"].append({"id": api})
        template = ET.fromstring(fixtures.fixture()[0].policies[fixtures.APIM + "/apis/model-a/policies/policy"])
        inbound = template.find("inbound")
        settings = "\n".join(("http", json.dumps({"serviceClass": "platform", "backendService": "synthetic"}),
                              json.dumps({"operationConstraints": {"legacy": {"kind": "bodyModel"}}})))
        inbound.find("set-variable").set("value", base64.b64encode(settings.encode()).decode())
        inbound.find("include-fragment[@fragment-id='model-audit']").attrib = {
            "id": "core-api-request-preparation", "fragment-id": "core-api-request-preparation"}
        inbound.find("set-backend-service").set("backend-id", "retired-backend")
        self.transport.refresh(api + "/policies/policy", {"value": ET.tostring(template, encoding="unicode")})
        for kind in ("operations", "schemas", "tools", "diagnostics"):
            self.transport.refresh(api + "/" + kind, value=[])
        self.transport.refresh(api + "/products", value=[])
        self.transport.refresh(api + "/revisions", value=[
            {"apiId": "/apis/retired;rev=1", "apiRevision": "1", "isCurrent": True, "isOnline": True}])
        self.transport.refresh(self.apim + "/subscriptions", value=[])
        self.transport.refresh(self.apim + "/backends/retired-backend", {"title": name, "protocol": "http"})
        self.transport.refresh(self.apim + "/namedValues/retired-backend-audience",
                               {"displayName": "retired-backend-audience", "secret": False})
        return api

    def test_unknown_operation_on_retired_api_is_not_deleted_with_its_parent(self):
        self.start()
        api = self.add_obsolete()
        child = api + "/operations/handwritten"
        self.transport.refresh(api + "/operations", value=[{"id": child}])
        self.transport.refresh(child, {"method": "GET", "urlTemplate": "/manual"})
        self.transport.refresh(child + "/policies/policy", {"value": graph.OPEN_PRODUCT_POLICY})
        with self.assertRaisesRegex(ValueError, "outside the managed API policy"):
            self.run_plan()
        self.assertEqual(self.writes(), [])

    def test_custom_closed_product_and_its_membership_are_retained_while_updating_global(self):
        self.start()
        product = self.apim + "/products/manual"
        api = self.apim + "/apis/model"
        self.transport.refresh(product, {"subscriptionRequired": True})
        self.transport.refresh(product + "/policies/policy", {"value": graph.OPEN_PRODUCT_POLICY})
        self.transport.inventory[api + "/products"]["body"]["value"].append({"id": api + "/products/manual"})
        before = copy.deepcopy(self.transport.inventory[api + "/products"])
        self.auth.update(value=fixtures.xml("replacement"), changed=True)
        self.run_plan()
        self.assertEqual(self.writes(), [("PUT", self.transport.global_id)])
        self.assertEqual(before, self.transport.inventory[api + "/products"])

    def test_additional_open_product_and_noninheriting_product_policy_are_rejected(self):
        self.start()
        product = self.apim + "/products/manual"
        api = self.apim + "/apis/model"
        self.transport.inventory[api + "/products"]["body"]["value"].append({"id": product})
        self.transport.refresh(product, {"subscriptionRequired": False})
        with self.assertRaisesRegex(ValueError, "must require a subscription"):
            self.run_plan()
        self.transport.refresh(product, {"subscriptionRequired": True})
        self.transport.refresh(product + "/policies/policy", {"value": fixtures.xml("unreviewed")})
        with self.assertRaisesRegex(ValueError, "inherit"):
            self.run_plan()
        self.assertEqual(self.writes(), [])

    def test_shared_backend_referenced_from_a_custom_policy_is_not_replaced(self):
        backend = {"title": "Model", "protocol": "http", "url": "https://current.example.com"}
        source = self.transport.source
        source["backends"].append({"suffix": "/backends/model-backend", "properties": backend})
        self.base.template["outputs"]["entraPublicationSource"]["value"] = copy.deepcopy(source)
        self.start()
        rid = self.apim + "/backends/model-backend"
        self.transport.refresh(rid, {**backend, "url": "https://existing.example.com"})
        manual = self.apim + "/apis/manual"
        self.transport.refresh(manual, {"type": "http", "subscriptionRequired": True})
        self.transport.refresh(manual + "/operations", value=[])
        self.transport.inventory[self.apim + "/apis"]["body"]["value"].append({"id": manual})
        self.transport.refresh(manual + "/policies/policy", {"value": graph.OPEN_PRODUCT_POLICY.replace(
            "</inbound>", '<set-backend-service backend-id="model-backend" /></inbound>')})
        with self.assertRaisesRegex(ValueError, "independent APIM policy"):
            self.run_plan()
        self.assertEqual(self.writes(), [])

    def test_unrelated_definition_kept_and_unused_owned_api_retired(self):
        self.start()
        self.transport.hook = self.mutations
        retired = self.add_obsolete()
        manual = self.apim + "/apis/manual"
        self.transport.refresh(manual, {"type": "http", "subscriptionRequired": True})
        self.transport.refresh(manual + "/tools", value=[])
        self.transport.inventory[self.apim + "/apis"]["body"]["value"].append({"id": manual})
        self.run_plan()
        self.assertEqual(self.writes(), [("DELETE", retired)])
        self.assertIn(manual, self.transport.inventory)
        self.assertEqual(self.plans[-1]["delete"], ["/apis/retired"])
        self.run_plan()
        self.assertEqual(self.plans[-1], {"create": [], "update": [], "delete": []})

    def test_direct_subscription_and_tool_reference_prevent_deletion(self):
        self.start()
        retired = self.add_obsolete()
        self.transport.refresh(self.apim + "/subscriptions", value=[{"properties": {"scope": "/apis/retired"}}])
        with self.assertRaisesRegex(ValueError, "direct subscription"):
            self.run_plan()
        self.transport.refresh(self.apim + "/subscriptions", value=[])
        manual = self.apim + "/apis/manual"
        self.transport.refresh(manual, {"type": "mcp", "subscriptionRequired": False})
        self.transport.inventory[self.apim + "/apis"]["body"]["value"].append({"id": manual})
        self.transport.refresh(manual + "/tools", value=[{"id": manual + "/tools/retained"}])
        self.transport.refresh(manual + "/tools/retained", {"operationId": retired + "/operations/invoke"})
        with self.assertRaisesRegex(ValueError, "retained tool"):
            self.run_plan()
        self.assertEqual(self.writes(), [])

    def test_credential_broker_is_a_read_only_dependency_of_the_single_current_manifest(self):
        self.start()
        _, broker_transport, broker_plan, app = fixtures.SourceTests("runTest").connection_fixture()
        self.plan["resourceStem"] = broker_plan["resourceStem"]
        self.plan["parameters"]["l7IngressSecretIdentifier"] = {"value": ""}
        url = "/namedValues/core-credential-broker-url"
        endpoint = broker_transport.inventory[fixtures.APIM + url]["body"]["properties"]
        self.transport.refresh(self.apim + url, endpoint)
        owned_app = self.apim.split("/providers/", 1)[0] + "/providers/" + app.split("/providers/", 1)[1]
        props = copy.deepcopy(broker_transport.inventory[app]["body"]["properties"])
        props["managedEnvironmentId"] = owned_app.rsplit("/containerApps/", 1)[0] + "/managedEnvironments/cae-test-fixture-broker"
        self.transport.refresh(owned_app, props)
        backend = self.apim + "/backends/credential-broker"
        self.transport.refresh(backend, {"protocol": "http", "url": endpoint["value"]})
        candidate = self.auth["value"].replace("</inbound>",
            '<set-variable name="connection" value="{{core-credential-broker-url}}" />'
            '<set-backend-service backend-id="credential-broker" /></inbound>')
        self.auth["value"] = candidate
        original = graph.complete_named_value_expectations
        def complete(manifest, plan, transport):
            self.assertNotIn(backend, manifest.backends)
            result = original(manifest, {**plan, "credentialLogin": {"configured": True}}, transport)
            self.assertIn(backend, result.backends)
            return result
        with mock.patch.object(graph, "complete_named_value_expectations", side_effect=complete) as checked:
            self.run_plan()
            checked.assert_called_once()
        self.assertEqual(self.writes(), [("PUT", self.transport.global_id)])
        self.assertEqual(self.transport.inventory[backend]["body"]["properties"]["url"], endpoint["value"])
