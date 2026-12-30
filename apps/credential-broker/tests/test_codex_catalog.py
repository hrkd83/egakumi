"""Codex のモデル選択欄に渡す内部カタログを合成の主体で検証する。"""
import json
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from credential_broker.app import create_app
from credential_broker.caller import UserCaller
from credential_broker.codex_catalog import _PROFILES
from _broker_support import BrokerTestCase, KEY, OWNER, TENANT


PATH = "/internal/codex/models"
URL = PATH + "?client_version=0.178.0"
BROKER = ("X-Core-Broker-Key", KEY)
USER = ("X-Core-Caller-Id", UserCaller(TENANT, OWNER).caller_id)
SUBSCRIPTION = ("X-Core-Subscription-Id", "subscription-a")
CATALOG = "FOUNDRY_RESPONSES_CATALOG"
ASTRA = {"name": "gpt-6.3-astra", "model": "gpt-6.3-astra", "version": "1"}
ROUTER = {"name": "model-router", "model": "model-router", "version": "1"}
GENERIC = {"name": "synthetic-deployment", "model": "synthetic-base", "version": "2026-01-01"}


def inventory(*items):
    return json.dumps({"schemaVersion": 1, "models": items})


class CodexCatalogTests(BrokerTestCase):
    def test_websocket_preference_is_controlled_only_by_verified_gateway_setting(self):
        items = (ROUTER, ASTRA, GENERIC)
        with patch.dict(os.environ, {CATALOG: inventory(*items)}), TestClient(create_app(self.service)) as client:
            for flag in (None, "false", "", "True", "1", "true", "false"):
                with self.subTest(flag=flag):
                    if flag is None:
                        os.environ.pop("RESPONSES_WEBSOCKET_ENABLED", None)
                    else:
                        os.environ["RESPONSES_WEBSOCKET_ENABLED"] = flag
                    models = client.get(URL, headers=[BROKER, USER]).json()["models"]
                    self.assertEqual([entry["prefer_websockets"] for entry in models], [flag == "true"] * 3)

    @patch.dict(os.environ, {CATALOG: inventory(ASTRA)})
    def test_verified_callers_see_the_deployed_astra_profile(self):
        with TestClient(create_app(self.service)) as client:
            for caller in (USER, SUBSCRIPTION):
                with self.subTest(kind=caller[0]):
                    response = client.get(URL, headers=[BROKER, caller])
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(response.headers["content-type"], "application/json")
                    catalog = response.json()
                    self.assertEqual(set(catalog), {"models"})
                    model, = catalog["models"]
                    self.assertEqual(model["slug"], "gpt-6.3-astra")
                    self.assertEqual(model["visibility"], "list")
                    self.assertTrue(model["supported_in_api"])
                    self.assertTrue(model["model_messages"]["instructions_template"])
                    self.assertIn(model["default_reasoning_level"],
                                  [item["effort"] for item in model["supported_reasoning_levels"]])
                    self.assertEqual(model["service_tiers"], [])
                    self.assertEqual(model["additional_speed_tiers"], [])
                    self.assertIsNone(model["default_service_tier"])
                    self.assertFalse(model["prefer_websockets"])
                    for value in (KEY, caller[1]):
                        self.assertNotIn(value, response.text)

    def test_deployment_order_aliases_and_model_specific_features(self):
        # 同名の配備でも基底モデルが違う場合、Astra 用の設定を使わない。
        items = (dict(GENERIC, name=ASTRA["name"], maxOutputTokens=8192, contextWindow=65536),
                 dict(ASTRA, name="other-deployment", contextWindow=512000), GENERIC)
        with patch.dict(os.environ, {CATALOG: inventory(*items)}), TestClient(create_app(self.service)) as client:
            response = client.get(URL, headers=[BROKER, USER])
        self.assertEqual(response.status_code, 200)
        models = response.json()["models"]
        self.assertEqual([entry["slug"] for entry in models], [item["name"] for item in items])
        self.assertEqual([entry["priority"] for entry in models], [1, 2, 3])
        first, astra, last = models
        self.assertEqual(astra["display_name"], items[1]["name"])
        self.assertTrue(astra["supported_reasoning_levels"])
        self.assertEqual((astra["context_window"], astra["max_context_window"]), (272000, 512000))
        self.assertEqual((first["context_window"], first["max_context_window"]), (65536, 65536))
        self.assertNotIn("context_window", last)
        for entry in (first, last):
            self.assertEqual(entry["input_modalities"], ["text"])
            self.assertEqual(entry["supported_reasoning_levels"], [])
            self.assertFalse(entry["supports_reasoning_summary_parameter"])
            self.assertFalse(entry["support_verbosity"])
            self.assertFalse(entry["prefer_websockets"])
            self.assertEqual(entry["experimental_supported_tools"], [])
            self.assertEqual(entry["service_tiers"], [])
            self.assertTrue(entry["model_messages"]["instructions_template"])
            self.assertNotEqual(entry["model_messages"], astra["model_messages"])

    def test_router_profile_depends_on_base_model_and_preserves_deployment_order(self):
        items = (dict(ROUTER, name="route-a"), dict(GENERIC, name="model-router"),
                 dict(ROUTER, name="route-b", model="Model-Router"), ASTRA)
        with patch.dict(os.environ, {CATALOG: inventory(*items)}), TestClient(create_app(self.service)) as client:
            response = client.get(URL, headers=[BROKER, USER])
        self.assertEqual(response.status_code, 200)
        models = response.json()["models"]
        self.assertEqual([entry["slug"] for entry in models], [item["name"] for item in items])
        self.assertEqual([entry["priority"] for entry in models], [1, 2, 3, 4])
        first, generic, second, astra = models
        for router in (first, second):
            self.assertEqual(router["default_reasoning_level"], "medium")
            self.assertEqual([level["effort"] for level in router["supported_reasoning_levels"]],
                             ["low", "medium", "high", "xhigh", "max", "ultra"])
            self.assertEqual(router["tool_mode"], "code_mode_only")
            self.assertFalse(router.get("use_responses_lite"))
            self.assertEqual(router["input_modalities"], ["text", "image"])
            self.assertEqual(router["service_tiers"], [])
            self.assertFalse(router["prefer_websockets"])
        self.assertIsNone(generic["default_reasoning_level"])
        self.assertEqual(generic["supported_reasoning_levels"], [])
        self.assertNotIn("tool_mode", generic)
        self.assertTrue(astra["use_responses_lite"])

    def test_fast_uses_supported_base_version_and_placement_not_the_deployment_name(self):
        versions = {"gpt-6-sol": "2026-09-22", "gpt-5.6-sol": "2026-07-09",
                    "gpt-5.6-terra": "2026-07-09", "gpt-5.5": "2026-04-24"}
        deployments = [dict(name=f"alias-{index}", model=base, version=version, sku="GlobalStandard",
                            location="japaneast") for index, (base, version) in enumerate(versions.items())]
        sol = deployments[0]
        enabled = deployments + [dict(sol, name="zone", location="East US", sku="DataZoneStandard"),
                                 dict(deployments[3], name="legacy", location="northeurope")]
        disabled = [
            dict(GENERIC, name="gpt-6-sol", location="eastus", sku="GlobalStandard"),
            dict(sol, name="wrong-version", version="other"),
            dict(sol, name="regional", sku="Standard"),
            dict(sol, name="unknown", location="synthetic"),
            dict(sol, name="zone-eu", location="westeurope", sku="DataZoneStandard"),
            dict(sol, name="north", location="northeurope"),
            dict(deployments[1], name="zone-other", location="eastus", sku="DataZoneStandard"),
            dict(name="no-placement", model=sol["model"], version=sol["version"]),
            dict(ROUTER, location="eastus", sku="GlobalStandard"),
            dict(ASTRA, location="eastus", sku="GlobalStandard"),
        ]
        with patch.dict(os.environ, {CATALOG: inventory(*enabled, *disabled)}), TestClient(create_app(self.service)) as client:
            response = client.get(URL, headers=[BROKER, USER])
        self.assertEqual(response.status_code, 200)
        models = response.json()["models"]
        self.assertEqual([m["slug"] for m in models], [d["name"] for d in enabled + disabled])
        for deployment, model in zip(enabled + disabled, models, strict=True):
            with self.subTest(name=deployment["name"]):
                self.assertNotIn("location", model)
                self.assertNotIn("sku", model)
                self.assertIsNone(model["default_service_tier"])
                fast = deployment in enabled
                self.assertEqual([tier["id"] for tier in model["service_tiers"]], ["priority"] if fast else [])
                self.assertEqual(model["additional_speed_tiers"], ["fast"] if fast else [])
                if fast:
                    self.assertEqual(model["default_reasoning_level"],
                                     _PROFILES[deployment["model"]]["default_reasoning_level"])
                    efforts = [level["effort"] for level in model["supported_reasoning_levels"]]
                    self.assertEqual("max" in efforts, deployment["model"] != "gpt-5.5")

    def test_official_profile_applies_only_to_matching_visible_deployments(self):
        entries = [dict(GENERIC, model=base, name=f"alias-{i}") for i, base in enumerate(_PROFILES)]
        entries.append(dict(GENERIC, name="other-sol", model="GPT-6-SOL", contextWindow=65536))
        with patch.dict(os.environ, {CATALOG: inventory(*entries)}), TestClient(create_app(self.service)) as client:
            response = client.get(URL, headers=[BROKER, USER])
        self.assertEqual(response.status_code, 200)
        expected = [entry for entry in entries if _PROFILES[entry["model"].casefold()]["visibility"] == "list"]
        models = response.json()["models"]
        self.assertEqual([m["slug"] for m in models], [item["name"] for item in expected])
        for index, (model, item) in enumerate(zip(models, expected, strict=True), start=1):
            original = _PROFILES[item["model"].casefold()]
            with self.subTest(base=item["model"]):
                self.assertEqual(model["priority"], index)
                self.assertEqual(model["display_name"], item["name"])
                for key in ("model_messages", "tool_mode", "multi_agent_version", "multi_agent_reasoning_effort",
                            "input_modalities", "supported_reasoning_levels", "default_reasoning_level"):
                    self.assertEqual(model.get(key), original.get(key))
                self.assertFalse(model["prefer_websockets"])
                self.assertIsNone(model["upgrade"])
                self.assertIsNone(model["availability_nux"])
                self.assertIsNone(model["default_service_tier"])
                self.assertEqual(model["service_tiers"], [])
                self.assertEqual(model["additional_speed_tiers"], [])
        self.assertEqual(models[-1]["context_window"], 65536)
        self.assertGreater(_PROFILES["gpt-6-sol"]["context_window"], 65536)
        self.assertEqual(_PROFILES["gpt-6-sol"]["default_service_tier"], "priority")

    def test_official_restrictions_take_precedence_over_placement(self):
        item = dict(name="alias", model="gpt-6-sol", version="2026-09-22", sku="GlobalStandard", location="japaneast")
        with patch.dict(os.environ, {CATALOG: inventory(item)}), TestClient(create_app(self.service)) as client:
            for changes in ({"supported_in_api": False}, {"minimal_client_version": "99.0.0"}):
                with patch.dict(_PROFILES[item["model"]], changes):
                    self.assertEqual(client.get(URL, headers=[BROKER, USER]).json()["models"], [])
            with patch.dict(_PROFILES[item["model"]], {"service_tiers": []}):
                model, = client.get(URL, headers=[BROKER, USER]).json()["models"]
                self.assertEqual(model["service_tiers"], [])
                self.assertEqual(model["additional_speed_tiers"], [])

    def test_only_the_verified_inventory_controls_visibility(self):
        with TestClient(create_app(self.service), headers=dict([BROKER, USER])) as client:
            for items in ((), (GENERIC,), (dict(ASTRA, name="synthetic-a"), dict(ASTRA, name="synthetic-b"))):
                with self.subTest(items=items), patch.dict(os.environ, {CATALOG: inventory(*items)}):
                    response = client.get(URL)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual([m["slug"] for m in response.json()["models"]], [i["name"] for i in items])

    def test_unavailable_inventory_is_not_published_or_echoed(self):
        malformed = [None, "", "not-json", "[]", "null", "{}", '{"schemaVersion":true,"models":[]}',
                     '{"schemaVersion":1,"models":[],"models":[]}', '{"schemaVersion":1,"models":{}}',
                     '{"schemaVersion":1,"models":[],"extra":0}', '{"schemaVersion":2,"models":[]}',
                     inventory(ASTRA, None), inventory(ASTRA, ASTRA), inventory(GENERIC, GENERIC),
                     inventory(GENERIC, dict(GENERIC, name=GENERIC["name"].upper())),
                     inventory(dict(GENERIC, instructions="synthetic-private")),
                     inventory(dict(GENERIC, name="invalid/name")), inventory(dict(GENERIC, name="a" * 65))]
        for field in ("name", "version", "model"):
            malformed.append(inventory({k: v for k, v in GENERIC.items() if k != field}))
            malformed.extend(inventory(dict(GENERIC, **{field: value}))
                             for value in ("", " ", " name", "name\tvalue", "a" * 161, False, 3, None))
        for field in ("maxOutputTokens", "contextWindow"):
            malformed.extend(inventory(ASTRA, dict(GENERIC, **{field: value}))
                             for value in (0, -1, True, None, 1.5, "123", 2**63))
        malformed.extend(inventory(dict(GENERIC, **attrs)) for attrs in (
            {"sku": "GlobalStandard"}, {"location": "eastus"}, {"location": False, "sku": "GlobalStandard"},
            {"location": "eastus", "sku": []}, {"location": "", "sku": "GlobalStandard"}))
        with TestClient(create_app(self.service), headers=dict([BROKER, USER])) as client:
            for index, raw in enumerate(malformed):
                with self.subTest(case=index), patch.dict(os.environ):
                    if raw is None:
                        os.environ.pop(CATALOG, None)
                    else:
                        os.environ[CATALOG] = raw
                    response = client.get(URL)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json()["error"], {"code": "CatalogUnavailable"})
                    self.assertNotIn("models", response.json())
                    self.assertNotIn("synthetic", response.text)
                    self.assertEqual(response.headers["cache-control"], "no-store")

    def test_rejects_missing_or_ambiguous_credentials(self):
        with TestClient(create_app(self.service)) as client:
            for headers, status in (
                ([USER], 401),
                ([("X-Core-Broker-Key", "wrong"), USER], 401),
                ([BROKER, BROKER, USER], 401),
                ([BROKER], 403),
                ([BROKER, USER, SUBSCRIPTION], 403),
                ([BROKER, USER, USER], 403),
                ([BROKER, SUBSCRIPTION, SUBSCRIPTION], 403),
                ([BROKER, ("X-Core-Caller-Id", "user:invalid")], 403),
                ([BROKER, ("X-Core-Subscription-Id", "not valid")], 403),
            ):
                response = client.get(URL, headers=headers)
                self.assertEqual(response.status_code, status)
                self.assertNotIn("models", response.json())

    @patch.dict(os.environ, {CATALOG: inventory(ASTRA, dict(GENERIC, model="gpt-5.5"))})
    def test_version_cutoff_and_strict_query(self):
        with TestClient(create_app(self.service), headers=dict([BROKER, USER])) as client:
            for version, count in (("0.99.9", 0), ("0.176.99", 0), ("0.177.0", 2), ("0.177.4", 2)):
                with self.subTest(version=version):
                    response = client.get(PATH, params={"client_version": version})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(response.json()["models"]), count)
            for query in ("", "?client_version=", "?client_version=0.178.0&client_version=0.178.0",
                          "?client_version=0.178.0&extra=true", "?client_version=0.178.0-alpha.5",
                          "?client_version=0.178", "?client_version=0.0178.0",
                          "?client_version=1.1234567890.1"):
                with self.subTest(query=query):
                    response = client.get(PATH + query)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["error"]["code"], "InvalidRequest")
            self.assertEqual(client.post(URL).status_code, 405)
