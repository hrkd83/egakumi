"""Codex の一覧取得を、コンパイルした API ポリシーと合成要求で検査する。"""

import copy
import json
import subprocess
import unittest
import xml.etree.ElementTree as ET

from tests.gateway.policies.test_inference_pii_masking import CONTEXT
from tests.gateway.publication.test_api_protocols import bound_coverage
from tests.support.arm_helpers import compiled_policy_value
from tests.support.bicep_helpers import compile_bicep
from tests.support.policy_expressions import single_expression
from tests.support.powershell import PWSH


class CodexModelsPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep("apps/api-gateway/api-publication.bicep")
        cls.api = next(api for api in bound_coverage()["apiDefinitions"] if api["name"] == "openai-inference-v1")
        cls.api["backendUrl"] = "https://models.example.invalid/openai/v1"
        cls.policy = ET.fromstring(compiled_policy_value(cls.template, {"apiDefinitions": [cls.api]}))
        cls.route = cls.policy.find("./inbound/choose[@id='codex-models']/when")

    def test_catalog_is_an_authenticated_rate_limited_get_without_inference(self):
        operation, = [op for op in self.api["operations"] if op["name"] == "codex-models"]
        self.assertEqual(("GET", "models/openai/v1/codex/models"),
                         (operation["method"], self.api["path"] + operation["urlTemplate"]))
        constraint = self.api["authorization"]["operationConstraints"]["codex-models"]
        self.assertEqual(("registeredOperation", "none"), (constraint["kind"], constraint["bodyFormat"]))
        inbound = self.policy.find("inbound")
        order = [node.get("fragment-id") or node.get("id") or node.tag for node in inbound]
        pos = order.index("codex-models")
        for name in ("base", "core-api-authentication-result", "core-rate-limit"):
            self.assertLess(order.index(name), pos)
        for name in ("core-pii-masking-control", "core-token-limits"):
            self.assertLess(pos, order.index(name))
        routing = inbound.find("./choose/when/set-backend-service[@backend-id='core-pii-relay']/../..")
        self.assertLess(pos, list(inbound).index(routing))
        self.assertIsNotNone(routing.find("./otherwise/authentication-managed-identity"))
        self.assertEqual(self.route.get("condition"), '@(context.Operation.Id == "codex-models")')
        send, = self.route.findall(".//send-request")
        self.assertEqual(send.get("mode"), "new")
        self.assertEqual(send.findtext("set-method"), "GET")
        self.assertEqual(send.findtext("set-url"),
                         '@("{{core-credential-broker-url}}/internal/codex/models?client_version=" + (string)context.Variables["codexClientVersion"])')
        self.assertIsNone(send.find("set-body"))
        headers = {h.get("name"): h for h in send.findall("set-header")}
        self.assertEqual(set(headers), {"X-Core-Broker-Key", "X-Core-Caller-Id", "X-Core-Subscription-Id"})
        self.assertEqual(headers["X-Core-Broker-Key"].findtext("value"), "{{core-credential-broker-secret}}")
        self.assertIn("gatewayDecision", headers["X-Core-Caller-Id"].findtext("value"))
        self.assertIn("context.Subscription.Id", headers["X-Core-Subscription-Id"].findtext("value"))
        self.assertEqual(headers["X-Core-Caller-Id"].get("exists-action"),
                         '@(context.Subscription == null ? "override" : "delete")')
        self.assertEqual(headers["X-Core-Subscription-Id"].get("exists-action"),
                         '@(context.Subscription == null ? "delete" : "override")')
        self.assertEqual(self.route[-1].tag, "return-response")
        self.assertEqual(self.route[-1].findtext("set-header[@name='Cache-Control']/value"), "no-store")
        self.assertEqual(self.route[-2].get("fragment-id"), "core-gateway-telemetry")

    def test_unpublished_catalog_operation_omits_the_internal_call(self):
        api = copy.deepcopy(self.api)
        api["operations"] = [op for op in api["operations"] if op["name"] != "codex-models"]
        api["authorization"]["operationConstraints"].pop("codex-models")
        policy = ET.fromstring(compiled_policy_value(self.template, {"apiDefinitions": [api]}))
        self.assertIsNone(policy.find("./inbound/choose[@id='codex-models']"))
        self.assertIsNotNone(policy.find("./inbound/choose/when/set-backend-service[@backend-id='core-pii-relay']"))

    @unittest.skipUnless(PWSH, "PowerShell is required for executing C# policy expressions")
    def test_version_and_response_expressions(self):
        # APIの実式を使う。Brokerが返す一覧を保持し、クエリと応答形式を確認する。
        def expression(name):
            value = self.route.find("set-variable[@name='" + name + "']").get("value")
            self.assertTrue(value.startswith("@{") and value.endswith("}"))
            return value[2:-1]

        source = CONTEXT.replace("public class Request {", """
            public class Url { public Dictionary<string, string[]> Query; }
            public class Request { public string Method; public Url OriginalUrl = new Url();
        """) + """
        public static class Catalog {
            static string Version(Context context) { __VERSION__ }
            static int Status(Context context) { __STATUS__ }
            static string Output(Context context) { return __OUTPUT__; }
            public static string Check(string json) {
                var results = new JArray();
                foreach (JObject sample in JArray.Parse(json)) {
                    var context = new Context();
                    context.Request.Method = (string)sample["method"];
                    context.Request.OriginalUrl.Query = sample["query"].ToObject<Dictionary<string,string[]>>();
                    context.Variables["codexClientVersion"] = Version(context);
                    if (sample["status"].Type != JTokenType.Null) {
                        context.Variables["codexModelsResponse"] = new Response {
                            StatusCode=(int)sample["status"], Body=new Body { Data=(string)sample["reply"] }
                        };
                    }
                    var status = Status(context);
                    context.Variables["gatewayAuditStatus"] = status;
                    results.Add(new JArray(status, Output(context)));
                }
                return results.ToString(Formatting.None);
            }
        }
        """
        source = source.replace("__VERSION__", expression("codexClientVersion"))
        source = source.replace("__STATUS__", expression("gatewayAuditStatus"))
        source = source.replace("__OUTPUT__", single_expression(self.route.findtext("./return-response/set-body")))
        valid = {"client_version": ["0.178.0"]}
        # Foundry の配備名やクライアント用設定を、APIM が書き換えず返すことを確認する。
        reply = json.dumps({"models": [{
            "slug": "synthetic-deployment",
            "base_instructions": "synthetic instructions\n" * 1024,
            "supported_reasoning_levels": [{"effort": "medium", "description": "synthetic"}],
        }]})
        base = {"query": valid, "method": "GET", "reply": reply, "status": 200}
        cases = [(200, base), (400, dict(base, method="POST"))]
        cases.extend((200, dict(base, reply=value)) for value in (
            '{"models":[]}', '{"models":[{"slug":"synthetic"}]}',
            '{"models":[{"slug":"synthetic-a","priority":2},{"slug":"synthetic-b","priority":1}]}',
        ))
        cases.extend((400, dict(base, query=q)) for q in (
            {}, {**valid, "unknown": ["1"]}, {"CLIENT_VERSION": ["0.178.0"]},
            {"client_version": ["0.178.0", "1.0.0"]},
            *({"client_version": [v]} for v in (
                "", "00.178.0", "0.178.0-alpha.5", "0.178", "0.178.0\n", "0.178.0&x=y", "0.178.０",
            )),
        ))
        cases.extend((502, dict(base, reply=value)) for value in (
            "{", "{}", '{"models":1}', '{"models":[{}]}', '{"models":[null]}', '{"models":[1]}',
            '{"models":[{"slug":null}]}', '{"models":[{"slug":1}]}', '{"models":[{"slug":""}]}',
            '{"models":[{"slug":"synthetic"},{"slug":"  "}]}',
            '{"models":[],"error":"synthetic-private-error"}',
        ))
        cases.extend((expected, dict(base, status=status, reply="synthetic-private-error"))
                     for status, expected in ((None, 503), (401, 502), (403, 502), (500, 502), (503, 503)))
        runner = r"""
$ErrorActionPreference='Stop'
$refs=@(Get-ChildItem (Join-Path $PSHOME 'ref/*.dll') | ForEach-Object FullName)+@([Newtonsoft.Json.Linq.JObject].Assembly.Location)
$inputData=ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd())
Add-Type -TypeDefinition $inputData.source -ReferencedAssemblies $refs -CompilerOptions '/nowarn:1701'
[Catalog]::Check($inputData.samples)
"""
        result = subprocess.run([PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", runner],
                                input=json.dumps({"source": source, "samples": json.dumps([v for _, v in cases])}),
                                text=True, encoding="utf-8", capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        results = json.loads(result.stdout)
        for (expected, request), (status, body) in zip(cases, results, strict=True):
            with self.subTest(request=request):
                self.assertEqual(status, expected)
                if expected == 200:
                    self.assertEqual(body, request["reply"])
                else:
                    self.assertEqual(json.loads(body), {"error": {"code": (
                        "InvalidClientVersion" if expected == 400 else "CatalogUnavailable")}})
