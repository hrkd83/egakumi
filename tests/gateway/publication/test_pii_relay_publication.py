"""PII の専用経路と事前配備した接続の読み戻しを合成データで検証。"""

from copy import deepcopy
import unittest
from unittest.mock import patch

from catalog.foundry_projection import project_foundry_apis
from tests.gateway.publication.test_api_protocols import bound_coverage
from tests.gateway.publication.test_publish_apis import add_pii_connections, publication_fixture, publish
from tests.gateway.publication.test_entra_publication import SyntheticTransport, publication, response


class PiiPublicationTests(unittest.TestCase):
    def setUp(self):
        config, state = publication_fixture()
        self.host = state["outputs"]["piiPlatform"]["backendHost"]
        self.config = config
        self.state = state
        coverage = bound_coverage()
        config["services"]["modelDeployments"] = coverage["services"]["modelDeployments"]
        self.api = next(api for api in coverage["apiDefinitions"] if api["name"] == "openai-inference-v1")
        self.image = next(api for api in coverage["apiDefinitions"] if api["name"] == "openai-images-v1")
        self.image["backendUrl"] = publish._foundry_openai_origin(state["outputs"]["names"]["foundryCreative"])
        self.flux = next(api for api in coverage["apiDefinitions"] if api["name"] == "blackforest-images-v1")
        config["apiDefinitions"] = [self.api]

    def test_approved_application_only(self):
        plan = publish.prepare_plan(self.config, self.state)
        self.assertEqual(plan["parameters"]["piiRelayHost"]["value"], self.host)
        self.state["outputs"]["piiPlatform"]["backendHost"] = "other.example.invalid"
        with self.assertRaises(ValueError):
            publish.prepare_plan(self.config, self.state)
        del self.state["outputs"]["piiPlatform"]
        with self.assertRaisesRegex(ValueError, "verified PII relay"):
            publish.prepare_plan(self.config, self.state)

    def test_publication_checks_the_active_application_and_apim_route(self):
        plan = publish.prepare_plan(self.config, self.state)
        transport = SyntheticTransport({})
        with patch("deployment.helpers.pii_platform.verify_pii_platform") as app, \
                patch("deployment.helpers.pii_routing.verify_routing") as route:
            app.return_value = {"backendHost": "different.example.invalid"}
            with self.assertRaisesRegex(ValueError, "changed before publication"):
                publish.verify_pii_dependencies(self.config, plan, transport)
            route.assert_not_called()
            app.return_value = self.state["outputs"]["piiPlatform"]
            publish.verify_pii_dependencies(self.config, plan, transport)
            route.assert_called_once_with(self.config, transport, app.return_value, provision_socket=False, after=True)
            route.side_effect = ValueError("missing relay ingress key")
            with self.assertRaisesRegex(ValueError, "missing relay"):
                publish.verify_pii_dependencies(self.config, plan, transport)

    def _prepared_connections(self, plan):
        inventory = {}
        add_pii_connections(inventory, plan)
        apim = plan["apimId"]
        backend = apim + "/backends/core-pii-relay"
        secret = apim + "/namedValues/core-pii-ingress-key"
        return backend, inventory[backend]["body"]["properties"], secret, inventory[secret]["body"]["properties"]

    def _fresh(self):
        plan = publish.prepare_plan(self.config, self.state)
        apim = plan["apimId"]
        backend, props, secret, named = self._prepared_connections(plan)
        inventory = {backend: response(backend, props), secret: response(secret, named)}
        for kind in ("apis", "policyFragments", "backends", "products", "namedValues", "loggers", "diagnostics"):
            rid = apim + "/" + kind
            inventory[rid] = response(rid, value=[{"id": child} for child in (backend, secret)
                                                  if child.startswith(rid + "/")])
        return plan, SyntheticTransport(inventory), backend, secret

    def test_fresh_publication_accepts_only_the_selected_prepared_pair(self):
        plan, transport, backend, secret = self._fresh()
        snapshot = publication.read_fresh_publication(plan, transport)
        self.assertTrue({backend, secret} <= snapshot.keys())
        publication.verify_snapshot(snapshot, transport)
        for rid in (backend, secret):
            self.assertEqual(sum(path == rid for _, path, *_ in transport.calls), 2)
        self.assertTrue(all(method == "GET" for method, *_ in transport.calls))
        broker = plan["apimId"] + "/backends/credential-broker"
        transport.inventory[plan["apimId"] + "/backends"]["body"]["value"].append({"id": broker})
        transport.inventory[broker] = response(broker, {"protocol": "http"})
        with self.assertRaisesRegex(ValueError, "Existing shared backends"):
            publication.read_fresh_publication(plan, transport)
        plan["credentialLogin"] = {"enabled": True}
        snapshot = publication.read_fresh_publication(plan, transport)
        self.assertTrue({backend, secret, broker} <= snapshot.keys())
        other = plan["apimId"] + "/backends/other"
        transport.inventory[plan["apimId"] + "/backends"]["body"]["value"].append({"id": other})
        with self.assertRaisesRegex(ValueError, "Existing shared backends"):
            publication.read_fresh_publication(plan, transport)

    def test_fresh_publication_rejects_unselected_or_incomplete_connections(self):
        for enabled, backend_present, key_present in ((False, True, True), (False, True, False),
                                                      (False, False, True), (True, True, False),
                                                      (True, False, True), (True, False, False)):
            plan, transport, backend, secret = self._fresh()
            if not enabled:
                del plan["parameters"]["piiRelayHost"]
            for rid, present in ((backend, backend_present), (secret, key_present)):
                if not present:
                    transport.inventory[rid.rsplit("/", 1)[0]]["body"]["value"] = []
            with self.subTest(enabled=enabled, backend=backend_present, key=key_present):
                with self.assertRaisesRegex(ValueError, "together"):
                    publication.read_fresh_publication(plan, transport)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_fresh_publication_checks_both_dependency_ids_and_settings(self):
        plan, transport, backend, secret = self._fresh()
        with patch.dict(plan["parameters"]["piiRelayHost"], value="other.invalid"):
            with self.assertRaisesRegex(ValueError, "selected application"):
                publication.read_fresh_publication(plan, transport)
        with patch.dict(plan["parameters"]["names"]["value"], apimVault="other"):
            with self.assertRaisesRegex(ValueError, "API vault"):
                publication.read_fresh_publication(plan, transport)
        kv = transport.inventory[secret]["body"]["properties"]["keyVault"]
        for rid, changes in ((backend, ({"url": "https://other.invalid"}, {"protocol": "soap"}, {"tls": {}},
                                        {"proxy": {"url": "https://other.invalid"}}, {"credentials": {"unexpected": True}},
                                        {"pool": {"services": ["other"]}}, {"resourceId": "/other"})),
                             (secret, ({"displayName": "other"}, {"secret": False}, {"value": "synthetic"},
                                       {"keyVault": kv | {"identityClientId": "other"}},
                                       {"keyVault": kv | {"secretIdentifier": "https://other.invalid/secrets/other"}},
                                       {"keyVault": kv | {"lastStatus": {"code": "Failed"}}}))):
            body = transport.inventory[rid]["body"]
            with patch.dict(body, id="/other"), self.assertRaisesRegex(ValueError, "different resource"):
                publication.read_fresh_publication(plan, transport)
            for change in (*changes, {"provisioningState": "Failed"}):
                with self.subTest(change=change), patch.dict(body["properties"], change), self.assertRaises(ValueError):
                    publication.read_fresh_publication(plan, transport)
        self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_fresh_publication_rechecks_unchanged_collections_and_individual_dependencies(self):
        plan, transport, backend, secret = self._fresh()
        snapshot = publication.read_fresh_publication(plan, transport)
        for rid, change in ((backend, {"url": "https://other.invalid"}), (secret, {"secret": False}),
                            (backend, {"provisioningState": "Updating"}), (secret, {"provisioningState": "Failed"})):
            with self.subTest(change=change), patch.dict(transport.inventory[rid]["body"]["properties"], change):
                with self.assertRaisesRegex(ValueError, "drifted"):
                    publication.verify_snapshot(snapshot, transport)
        for rid in (backend, secret):
            collection = rid.rsplit("/", 1)[0]
            with patch.dict(transport.inventory[collection]["body"], value=[]), self.assertRaisesRegex(ValueError, "drifted"):
                publication.verify_snapshot(snapshot, transport)
        self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_rest_cutover_verifies_private_backend_and_key_before_writes(self):
        from deployment.helpers import pii_platform
        from tests.gateway.publication import test_publish_apis as fixtures

        fixture = fixtures.PublicationTests()
        fixture.setUp()
        plan = publish.prepare_plan(self.config, self.state)
        inventory = fixture.inventory
        inventory[plan["deploymentId"]] = fixtures.ok({}, 404)
        apim = plan["apimId"]
        service = inventory[apim]["body"]
        service.update(name=apim.rsplit("/", 1)[-1], type="Microsoft.ApiManagement/service",
                       location=self.config["location"])
        service["tags"]["module"] = "svc"
        service["properties"].update(provisioningState="Succeeded",
                                     gatewayUrl="https://" + service["name"] + ".azure-api.net")
        backend, props, secret, named = self._prepared_connections(plan)
        with (patch.object(pii_platform, "verify_pii_platform", return_value=self.state["outputs"]["piiPlatform"]),
              patch.object(publish, "verify_credential_login"),
              patch.object(publish, "verify_foundry_inventory"),
              patch.object(publish, "merge_firewall", side_effect=RuntimeError("reached firewall")) as merge):
            for change, auth, message in (({"proxy": {"url": "https://other.invalid"}}, named, "PII backend"),
                                          ({"pool": {"services": ["other"]}}, named, "PII backend"),
                                          ({"resourceId": "/other"}, named, "PII backend"),
                                          ({}, named | {"secret": False}, "Key Vault"),
                                          ({}, named, "reached firewall")):
                inventory[backend] = fixtures.ok({"id": backend, "properties": props | change})
                inventory[secret] = fixtures.ok({"id": secret, "properties": auth})
                transport = fixtures.Transport(inventory)
                with self.subTest(message=message, change=change):
                    with self.assertRaisesRegex((ValueError, RuntimeError), message):
                        publish.execute_plan(self.config, self.state, plan, fixture.template, transport)
                    self.assertTrue(all(method == "GET" and "/apis/core-responses-ws" not in path
                                        for method, path, *_ in transport.calls))
            merge.assert_called_once()

    def test_each_flux_deployment_can_be_published_independently(self):
        constraints = self.flux["authorization"]["operationConstraints"]
        for name in ("flux2-flex-generate", "flux2-pro-generate"):
            with self.subTest(operation=name):
                deployment = {"foundry": self.flux["foundry"], "name": constraints[name]["allowedModels"][0]}
                projected, = project_foundry_apis([self.flux], [deployment])
                self.assertEqual([op["name"] for op in projected["operations"] if "piiMasking" in op], [name])
                self.config["apiDefinitions"] = [projected]
                self.config["services"]["modelDeployments"] = [deployment]
                plan = publish.prepare_plan(self.config, self.state)
                self.assertEqual(plan["parameters"]["piiRelayHost"]["value"], self.host)

    def test_unmasked_operations_still_verify_the_relay_without_selecting_it(self):
        for api in (self.api, self.flux):
            unmasked = [op for op in api["operations"] if "piiMasking" not in op]
            self.assertTrue(unmasked)
            definitions = [api | {"operations": unmasked}]
            with self.assertRaisesRegex(ValueError, "verified PII relay"):
                publish._pii_relay_host(self.config, {}, definitions)
            self.assertEqual(publish._pii_relay_host(self.config, self.state["outputs"], definitions), self.host)
            self.assertTrue(all("piiMasking" not in op for op in definitions[0]["operations"]))

    def test_unmasked_publication_stops_before_writes_if_app_or_rest_dependency_is_missing(self):
        from tests.gateway.publication import test_publish_apis as fixtures

        fixture = fixtures.PublicationTests()
        fixture.setUp()
        plan = fixture.plan
        self.assertFalse(any("piiMasking" in op for api in plan["parameters"]["apiDefinitions"]["value"]
                             for op in api["operations"]))
        backend, _, secret, _ = self._prepared_connections(plan)
        app = publish._scope(fixture.config, "svc") + "/providers/Microsoft.App/containerApps/ca-test-fixture-pii"
        for rid in (app, backend, secret):
            transport = fixtures.Transport({**fixture.inventory, rid: fixtures.ok({}, 404)})
            with self.subTest(resource=rid):
                with self.assertRaises((publish.DeploymentError, ValueError)):
                    publish.execute_plan(fixture.config, fixture.state, plan, fixture.template, transport)
                self.assertEqual(transport.calls[-1][1].split("?")[0], rid)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_image_cutover_uses_existing_xml_diff_before_writes(self):
        self.config["apiDefinitions"] = [self.api, self.image, self.flux]
        plan = publish.prepare_plan(self.config, self.state)
        transport = SyntheticTransport({})
        plans = []
        check = publish._pii_image_preflight(plan, None, transport, reconcile=True, on_plan=plans.append)
        for op in ("/apis/openai-images-v1/operations/image-generate",
                   "/apis/blackforest-images-v1/operations/flux2-flex-generate",
                   "/apis/blackforest-images-v1/operations/flux2-pro-generate"):
            policy = op + "/policies/policy"
            for action in ("create", "update"):
                with self.subTest(op=op, action=action), self.assertRaisesRegex(ValueError, "preserve the selected PII relay URI"):
                    check({"create": [], "update": [], "delete": []} | {action: [policy]})
            new = {"create": [op, policy], "update": [], "delete": []}
            check(new)
            self.assertEqual(plans.pop(), new)
        compatible = {"create": [], "update": [
            "/apis/openai-images-v1/policies/policy",
            "/apis/openai-images-v1/operations/image-edit/policies/policy",
            "/apis/openai-inference-v1/operations/responses-create/policies/policy",
            "/apis/openai-inference-v1/operations/chat-completions/policies/policy"], "delete": []}
        check(compatible)
        self.assertEqual(plans, [compatible])
        self.assertFalse(transport.calls)

    def test_non_image_publication_does_not_require_image_checks(self):
        plan = publish.prepare_plan(self.config, self.state)
        transport = SyntheticTransport({})
        for reconcile in (True, False):
            self.assertIsNone(publish._pii_image_preflight(plan, None, transport, reconcile=reconcile, on_plan=None))
        self.assertFalse(transport.calls)

    def test_resume_checks_only_selected_existing_image_operations(self):
        self.config["apiDefinitions"] = [self.image]
        plan = publish.prepare_plan(self.config, self.state)
        op = "/apis/openai-images-v1/operations/image-generate"
        suffix = op + "/policies/policy"
        rid = plan["apimId"] + op
        policy = plan["apimId"] + suffix
        rewrite = '<rewrite-uri template="/openai/v1/images/generations?api-version=preview" copy-unmatched-params="false"/>'
        legacy = ('<policies><inbound><base/>' + rewrite + '</inbound><backend><base/></backend>'
                  '<outbound><base/></outbound><on-error><base/></on-error></policies>')
        guarded = legacy.replace(rewrite, '<choose><when condition="@(!context.Variables.ContainsKey('
                                 '&quot;gatewayPiiRelaySelected&quot;))">' + rewrite + '</when></choose>')
        source = {"policies": [{"suffix": suffix, "value": guarded}]}
        transport = SyntheticTransport({})

        def check():
            publish._pii_image_preflight(plan, source, transport, reconcile=False, on_plan=None)

        check()
        self.assertEqual([item[1] for item in transport.calls], [rid])
        transport.refresh(rid, {"method": "POST"})
        for value in (None, legacy, guarded.replace("!context", "context")):
            if value is not None:
                transport.refresh(policy, {"value": value})
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "preserve the selected PII relay URI"):
                check()
        transport.refresh(policy, {"value": guarded})
        check()
        self.assertTrue(all(method == "GET" and path in (rid, policy) for method, path, *_ in transport.calls))

    def test_masking_profile_change_requires_explicit_route(self):
        altered = deepcopy(self.api)
        altered["operations"][0]["piiMasking"] = "prompt"
        with self.assertRaises(ValueError):
            publish._pii_relay_host(self.config, self.state["outputs"], [altered])

    def test_retained_operations_require_the_exact_profile_and_backend(self):
        op = next(item for item in self.flux["operations"] if item["name"] == "flux2-pro-generate")
        missing = {key: value for key, value in op.items() if key != "piiMasking"}
        for altered in (missing, op | {"piiMasking": None}, op | {"piiMasking": "chat"},
                        op | {"name": "unknown"}, missing | {"name": "unknown"},
                        op | {"name": "flux2-flex-edit"}, op | {"method": "GET"}, op | {"backendOverride": {}}):
            with self.subTest(operation=altered["name"], profile=altered.get("piiMasking")), self.assertRaises(ValueError):
                publish._pii_relay_host(self.config, self.state["outputs"], [self.flux | {"operations": [altered]}])
        for changes in ({"name": "another-api"}, {"apiType": "websocket"}, {"credentialConnection": {}}):
            with self.subTest(api=changes), self.assertRaises(ValueError):
                publish._pii_relay_host(self.config, self.state["outputs"], [self.flux | changes])

    def test_inventory_rejects_different_origin_key_and_tls(self):
        plan = publish.prepare_plan(self.config, self.state)
        apim = plan["apimId"]
        policy = ('<policies><inbound><set-backend-service backend-id="core-pii-relay" />'
                  '<set-header name="X-Core-Pii-Key" exists-action="override"><value>{{core-pii-ingress-key}}</value>'
                  '</set-header></inbound><backend><forward-request /></backend><outbound /><on-error /></policies>')
        manifest = publication.PolicyManifest(apim, {apim + "/policies/policy": policy}, {}, {}, {}, {})
        backend, props, secret, named = self._prepared_connections(plan)

        def resolve(target, auth):
            transport = SyntheticTransport({backend: response(backend, target), secret: response(secret, auth)})
            return publication.complete_named_value_expectations(manifest, plan, transport)

        self.assertIn(backend, resolve(props, named).backends)
        for changed in ({"url": "https://different.invalid"}, {"tls": {}}, {"credentials": {"unexpected": True}},
                        {"proxy": {"url": "https://other.invalid"}}, {"pool": {"services": ["other"]}}, {"resourceId": "/other"}):
            with self.assertRaises(ValueError):
                resolve(props | changed, named)
        with self.assertRaises(ValueError):
            resolve(props, named | {"keyVault": {"secretIdentifier": "https://other.invalid/secrets/other"}})
