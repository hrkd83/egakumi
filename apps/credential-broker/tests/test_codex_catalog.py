"""Codex のモデル選択欄に渡す内部カタログを合成の主体で検証する。"""
from fastapi.testclient import TestClient

from credential_broker.app import create_app
from credential_broker.caller import UserCaller
from _broker_support import BrokerTestCase, KEY, OWNER, TENANT


PATH = "/internal/codex/models"
URL = PATH + "?client_version=0.178.0"
BROKER = ("X-Core-Broker-Key", KEY)
USER = ("X-Core-Caller-Id", UserCaller(TENANT, OWNER).caller_id)
SUBSCRIPTION = ("X-Core-Subscription-Id", "subscription-a")


class CodexCatalogTests(BrokerTestCase):
    def test_only_astra_is_visible_for_each_verified_caller(self):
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

    def test_version_cutoff_and_strict_query(self):
        with TestClient(create_app(self.service), headers=dict([BROKER, USER])) as client:
            for version, count in (("0.99.9", 0), ("0.176.99", 0), ("0.177.0", 1), ("0.177.4", 1)):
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
