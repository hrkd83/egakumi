"""推論本文のマスキング判定と転送の境界を実ポリシー式で確認する。"""

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from deployment.helpers.apim_audit import render_audit_policy
from tests import REPOSITORY
from tests.gateway.publication.test_api_protocols import bound_coverage
from tests.support.arm_helpers import compiled_policy_value
from tests.support.bicep_helpers import compile_bicep
from tests.support.policy_expressions import single_expression
from tests.support.powershell import PWSH


POLICIES = REPOSITORY / "apps/api-gateway/policies"
REST = POLICIES / "api-templates/rest/rest.xml"
MODE = "X-PII-Masking"


CONTEXT = r'''
using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

public class Body {
    public string Data;
    public int Reads;
    public T As<T>(bool preserveContent = false) {
        Reads++;
        if (typeof(T) == typeof(string)) { return (T)(object)Data; }
        if (typeof(T) == typeof(byte[])) { return (T)(object)Encoding.UTF8.GetBytes(Data); }
        return (T)(object)JObject.Parse(Data);
    }
}
public class Request {
    public Body Body = new Body();
    public Dictionary<string,string[]> Headers = new Dictionary<string,string[]>(StringComparer.OrdinalIgnoreCase);
}
public interface IResponse {
    int StatusCode { get; }
    Body Body { get; }
}
public class Response : IResponse {
    public int StatusCode { get; set; }
    public Body Body { get; set; }
}
public class NamedContext { public string Id; }
public class Context {
    public Request Request = new Request();
    public NamedContext Operation = new NamedContext { Id = "synthetic-operation" };
    public Dictionary<string,object> Variables = new Dictionary<string,object>();
}
public static class Extensions {
    public static string GetValueOrDefault(this Dictionary<string,string[]> headers, string key, string fallback) {
        return headers.TryGetValue(key, out var values) ? String.Join(",", values) : fallback;
    }
    public static T GetValueOrDefault<T>(this Dictionary<string,object> variables, string key, T fallback = default(T)) {
        return variables.TryGetValue(key, out var value) && value is T ? (T)value : fallback;
    }
}
'''


CSHARP = CONTEXT + r'''
public static class InferenceMaskingFixture {
    static int Control(Context context) { __CONTROL__ }
    static bool Reject(Context context) { return __REJECT__; }
    static bool Relay(Context context) { __RELAY__ }
    static string Mask(Context context) { return __MASK__; }

    public static string Run(string json) {
        var results = new JArray();
        foreach (JObject sample in JArray.Parse(json)) {
            var context = new Context();
            context.Operation.Id = (string)sample["operation"];
            context.Variables["gatewayControlSettings"] = (string)sample["settings"];
            if (sample["header"].Type != JTokenType.Null) {
                context.Request.Headers["X-PII-Masking"] = sample["header"].ToObject<string[]>();
            }
            var status = Control(context);
            context.Variables["gatewayPiiMaskStatus"] = status;
            context.Request.Headers.Remove("X-PII-Masking");
            var route = Reject(context) ? "rejected" : Relay(context) ? "relay:" + Mask(context) : "direct";
            results.Add(new JArray(status, route, context.Request.Body.Reads));
        }
        return results.ToString(Formatting.None);
    }
}
'''


def run_fixture(source, cases):
    with tempfile.TemporaryDirectory(prefix="core-inference-pii-") as directory:
        path = Path(directory)
        (path / "fixture.cs").write_text(source, encoding="utf-8")
        (path / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
        (path / "run.ps1").write_text(
            "$ErrorActionPreference='Stop'\n"
            "$refs=@(Get-ChildItem (Join-Path $PSHOME 'ref/*.dll')|ForEach-Object FullName)"
            "+@([Newtonsoft.Json.Linq.JObject].Assembly.Location)\n"
            "Add-Type -TypeDefinition (Get-Content -Raw (Join-Path $PSScriptRoot 'fixture.cs'))"
            " -ReferencedAssemblies $refs -CompilerOptions '/nowarn:1701'\n"
            "[InferenceMaskingFixture]::Run((Get-Content -Raw (Join-Path $PSScriptRoot 'cases.json')))\n",
            encoding="utf-8")
        result = subprocess.run(
            [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path / "run.ps1")],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            env={**os.environ, "DOTNET_BUNDLE_EXTRACT_BASE_DIR": str(path / "dotnet")},
        )
        if result.returncode:
            raise AssertionError("Actual inference PII expressions did not execute:\n" + result.stderr)
        return json.loads(result.stdout)


class InferencePiiMaskingTests(unittest.TestCase):
    def test_standard_text_routes_opt_in_without_opt_in_on_image_edits(self):
        apis = REPOSITORY / "apps/api-gateway/apis"
        expected = {
            "openai-inference-v1.json": {"chat-completions": "chat", "responses-create": "responses"},
            "openai-images-v1.json": {"image-generate": "prompt"},
            "blackforest-images-v1.json": {"flux2-flex-generate": "prompt", "flux2-pro-generate": "prompt"},
        }
        for name, profiles in expected.items():
            with self.subTest(api=name):
                operations = json.loads((apis / name).read_text(encoding="utf-8"))["operations"]
                self.assertEqual({item["name"]: item["piiMasking"] for item in operations if "piiMasking" in item},
                                 profiles)

    def test_rest_stops_masking_errors_before_backend_dispatch(self):
        source = REST.read_text(encoding="utf-8")
        start = source.index("__PII_MASKING_XML__")
        self.assertGreater(start, source.index('fragment-id="core-api-authentication-result"'))
        self.assertGreater(start, source.index('fragment-id="core-model-limits"'))
        self.assertGreater(start, source.index('fragment-id="core-rate-limit"'))
        self.assertGreater(start, source.index("__GATEWAY_RESPONSES_BODY_CSHARP__"))
        self.assertLess(start, source.index("__DEFAULT_BACKEND_XML__"))
        rest = ET.fromstring(render_audit_policy(source))
        rejection = rest.find("./inbound/choose[@id='core-pii-masking-result']/when")
        self.assertIn("gatewayPiiMaskStatus", rejection.get("condition"))
        self.assertIn(MODE, rejection.get("condition"))
        self.assertIsNotNone(rejection.find("./return-response/set-status"))

    def test_inference_table_and_resume_require_the_same_masking_policy(self):
        from validation.pii.exercise import VerificationError, fixture_rows, pii_rules, verification_report

        cases = fixture_rows()
        self.assertEqual(195, len(cases))
        self.assertEqual({key for key, row in cases.items() if not row["mask"]}, pii_rules.PRESERVED)
        self.assertEqual(17, len(pii_rules.PRESERVED))
        for tag in ("Date", "Age", "DateOfBirth", "IPAddress", "ExpirationDate"):
            self.assertFalse(cases[tag]["mask"])
        for tag in ("PhoneNumber", "BankAccountNumber"):
            self.assertTrue(cases[tag]["mask"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "results.json"
            report = verification_report(path, cases)
            path.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(report, verification_report(path, cases))
            for field in ("currentApi", "modelVersion", "policy"):
                with self.subTest(field=field):
                    path.write_text(json.dumps({**report, field: "other"}), encoding="utf-8")
                    with self.assertRaises(VerificationError):
                        verification_report(path, cases)
            del report["policy"]
            path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(VerificationError):
                verification_report(path, cases)

    def test_verification_matches_category_or_type_only_at_the_expected_target(self):
        from validation.pii.exercise import detection_status

        case = {"text": "🍎 24", "target": "24"}
        entities = [{"offset": 0, "length": 2, "category": "Person"},
                    {"offset": 3, "length": 2, "category": "Numeric", "type": "Age"}]
        self.assertEqual("expected_tag_detected", detection_status("Age", case, entities))
        self.assertEqual("expected_tag_detected", detection_status("Numeric", case, entities))
        self.assertEqual("different_tag_on_target", detection_status("Person", case, entities))

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_header_and_operation_select_masking_and_backend_without_reading_body(self):
        template = compile_bicep("apps/api-gateway/api-publication.bicep")
        source = None
        cases = []
        expected = []
        for api in bound_coverage()["apiDefinitions"]:
            if not any("piiMasking" in op for op in api.get("operations", [])):
                continue
            params = {"apiDefinitions": [api | {"backendUrl": "https://models.example.invalid"}],
                      "piiRelayHost": "relay.example.invalid"}
            inbound = ET.fromstring(compiled_policy_value(template, params)).find("inbound")
            encoded = inbound.find("./set-variable[@name='gatewayApiSettingsSource']").get("value")
            settings = base64.b64decode(encoded).decode().split("\n", 2)[2]
            control = inbound.find("./set-variable[@name='gatewayPiiMaskStatus']")
            remove = inbound.find("./set-header[@name='X-PII-Masking']")
            decision = inbound.find("./choose[@id='core-pii-masking-result']")
            branch = inbound.find("./choose/when/set-backend-service[@backend-id='core-pii-relay']/..")
            self.assertEqual(remove.get("exists-action"), "delete")
            self.assertLess(list(inbound).index(control), list(inbound).index(remove))
            self.assertLess(list(inbound).index(remove), list(inbound).index(decision))
            expressions = (CSHARP.replace("__CONTROL__", control.get("value")[2:-1])
                           .replace("__REJECT__", single_expression(decision.find("when").get("condition")))
                           .replace("__RELAY__", branch.get("condition")[2:-1])
                           .replace("__MASK__", single_expression(branch.findtext("set-header[@name='X-Core-Pii-Mask']/value"))))
            if source is not None:
                self.assertEqual(source, expressions)
            source = expressions
            for operation in api["operations"]:
                if operation["name"] == "codex-models":
                    # 一覧取得はこの判定より先に終了する。
                    continue
                enabled = "piiMasking" in operation
                for header in (None, ["true"], ["false"], [""], ["TRUE"], ["true", "true"], ["true,false"]):
                    cases.append({"operation": operation["name"], "settings": settings, "header": header})
                    if enabled and header in (None, ["true"]):
                        expected.append([200, "relay:true", 0])
                    elif enabled and header == ["false"]:
                        expected.append([204, "relay:false", 0])
                    elif header is None:
                        expected.append([204, "direct", 0])
                    else:
                        expected.append([400, "rejected", 0])
        self.assertTrue(cases)
        for case, result, target in zip(cases, run_fixture(source, cases), expected, strict=True):
            with self.subTest(operation=case["operation"], header=case["header"]):
                self.assertEqual(result, target)
