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
from tests.support.policy_expressions import single_expression
from tests.support.powershell import PWSH
from validation.coverage_client import png_blue


POLICIES = REPOSITORY / "apps/api-gateway/policies"
MASKING = POLICIES / "fragments/request/core-pii-masking/core-pii-masking.xml"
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
    public static int Control(Context context) { __CONTROL__ }
    public static JObject Prepare(Context context) { __PREPARE__ }
    public static string BrokerUrl(Context context) { __BROKER_URL__ }
    public static string RequestBody(Context context) { __REQUEST__ }
    public static string Apply(Context context) { __APPLY__ }
    public static int ServiceStatus(Context context) { __SERVICE_STATUS__ }
    public static bool RewriteBody(Context context) { __REWRITE_BODY__ }
    public static string Output(Context context) { __OUTPUT__ }

    static JObject PlainObject(string raw) {
        return JsonConvert.DeserializeObject<JObject>(raw, new JsonSerializerSettings { DateParseHandling = DateParseHandling.None });
    }

    static void ProcessBody(Context context, JObject sample, JObject result) {
        var prepared = Prepare(context);
        int status = (int)prepared["status"];
        result["status"] = status;
        if (status != 200) { return; }
        context.Variables["gatewayPiiMaskPrepared"] = prepared;
        var progress = new JObject(new JProperty("status", 200), new JProperty("spans", new JArray()));
        context.Variables["gatewayPiiMaskProgress"] = progress.ToString(Formatting.None);
        if (((JArray)prepared["documents"]).Count > 0) {
            string payload = RequestBody(context);
            if (payload == "") { result["status"] = 500; return; }
            JObject request = PlainObject(payload);
            result["brokerRequest"] = request;
            result["brokerUrl"] = BrokerUrl(context);
            var rows = new JArray();
            var mode = (string)sample["reply"] ?? "normal";
            foreach (var item in (JArray)request["documents"]) {
                string text = (string)item["text"];
                int offset = mode == "argument-value" ? text.IndexOf("Name", StringComparison.Ordinal) : 0;
                var spans = sample["spans"]?.DeepClone() ?? new JArray(new JObject(
                    new JProperty("offset", offset), new JProperty("length", 4)));
                if (mode == "no-spans") { spans = new JArray(); }
                if (mode == "marker-only") {
                    int marker = text.IndexOf("Name", StringComparison.Ordinal);
                    spans = marker < 0 ? new JArray() : new JArray(new JObject(
                        new JProperty("offset", marker), new JProperty("length", 4)));
                }
                rows.Add(new JObject(new JProperty("id", item["id"]), new JProperty("spans", spans)));
            }
            var version = mode == "wrong-version" ? 2 : 1;
            if (mode == "wrong-document-id") { rows[0]["id"] = "other"; }
            if (mode == "missing-document") { rows.RemoveAt(0); }
            if (mode == "duplicate-id") { rows[1]["id"] = rows[0]["id"]; }
            if (mode == "not-spans") { rows[0]["spans"] = null; }
            if (mode == "malformed-span") { rows[0]["spans"][0]["offset"] = -1; }
            if (mode == "reverse") { rows = new JArray(rows.Reverse()); }
            if (mode != "no-response") {
                context.Variables["gatewayPiiMaskSpanResponse"] = new Response {
                    StatusCode = Int32.TryParse(mode, out var code) ? code : 200
                };
            }
            status = ServiceStatus(context);
            if (status == 200) {
                context.Variables["gatewayPiiMaskSpanReply"] = mode == "invalid-json" ? "{" : new JObject(
                    new JProperty("schemaVersion",version), new JProperty("documents",rows)).ToString(Formatting.None);
                progress = PlainObject(Apply(context));
                context.Variables["gatewayPiiMaskProgress"] = progress.ToString(Formatting.None);
                status = (int)progress["status"];
            }
            result["status"] = status;
            if (status != 200) { return; }
        }
        context.Variables["gatewayPiiMaskStatus"] = status;
        result["bodyRewritten"] = RewriteBody(context);
        if (!(bool)result["bodyRewritten"]) {
            result["output"] = PlainObject(context.Request.Body.Data);
            return;
        }
        var masked = Output(context);
        if (System.String.IsNullOrEmpty(masked)) { result["status"] = 422; }
        else { result["output"] = PlainObject(masked); }
    }

    public static string Run(string cases) {
        var seen = new JObject();
        foreach (var sample in JArray.Parse(cases).OfType<JObject>()) {
            var context = new Context();
            context.Request.Body.Data = (string)sample["body"] ?? "{}";
            context.Request.Headers["Content-Type"] = new [] { (string)sample["contentType"] ?? "application/json" };
            if (sample["contentEncoding"]?.Type == JTokenType.String) {
                context.Request.Headers["Content-Encoding"] = new [] { (string)sample["contentEncoding"] };
            }
            if (sample["header"] is JArray values) {
                context.Request.Headers["X-PII-Masking"] = values.Values<string>().ToArray();
            }
            var operationModes = new JObject();
            if (sample["profile"]?.Type == JTokenType.String) {
                operationModes[context.Operation.Id] = sample["profile"];
            }
            context.Variables["gatewayControlSettings"] = new JObject(
                new JProperty("piiMaskingOperations", operationModes)).ToString(Formatting.None);
            context.Variables["gatewayPiiVocabulary"] = __VOCABULARY_JSON__;
            context.Variables["gatewayDecision"] = new JObject(
                new JProperty("allowed", true), new JProperty("callerId", (string)sample["caller"] ?? "subscription:synthetic"), new JProperty("method", (string)sample["method"] ?? "user")).ToString(Formatting.None);
            var result = new JObject(new JProperty("status", Control(context)));
            if ((int)result["status"] == 200 && sample["body"] != null) { ProcessBody(context, sample, result); }
            result["bodyReads"] = context.Request.Body.Reads;
            seen[(string)sample["name"]] = result;
        }
        return seen.ToString(Formatting.None);
    }
}
'''


VALIDATION_ADAPTER = CONTEXT + r'''
public static class InferenceMaskingFixture {
    static string RequestBody(Context context) { __REQUEST__ }
    static string Reply(Context context) { __REPLY__ }

    public static string Run(string cases) {
        var sample = JObject.Parse(cases);
        var context = new Context();
        context.Variables["gatewayPiiMaskSpanRequest"] = sample["request"].ToString(Formatting.None);
        context.Variables["gatewayPiiMaskSpanResponse"] = new Response {
            StatusCode = 200, Body = new Body { Data = sample["response"].ToString(Formatting.None) }
        };
        return new JObject(new JProperty("request", JObject.Parse(RequestBody(context))),
                           new JProperty("reply", JObject.Parse(Reply(context)))).ToString(Formatting.None);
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


def read_expressions():
    root = ET.fromstring(render_audit_policy(MASKING.read_text(encoding="utf-8")))
    snippets = {}
    snippets["broker_url"] = root.findtext(".//send-request/set-url").strip()[2:-1]
    for element in root.iter():
        prefix = element.get("id", "")
        if prefix.startswith("core-pii-masking-"):
            raw = (element.get("value") or element.text or "").strip()
            if raw.startswith("@{") and raw.endswith("}"):
                snippets[prefix.removeprefix("core-pii-masking-").replace("-", "_")] = raw[2:-1]
    rewrite = next(when for when in root.iter("when") if when.find("./set-variable[@id='core-pii-masking-output']") is not None)
    snippets["rewrite_body"] = "return " + single_expression(rewrite.get("condition")) + ";"
    return snippets


def run_masking(cases):
    vocabulary = ET.parse(MASKING).find(".//set-variable[@name='gatewayPiiVocabulary']").get("value")
    source = CSHARP.replace("__VOCABULARY_JSON__", json.dumps(vocabulary))
    expressions = read_expressions()
    for name in expressions:
        source = source.replace("__" + name.upper() + "__", expressions[name])
    return run_fixture(source, cases)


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

    def test_masking_fragment_strips_the_header_and_uses_only_the_authenticated_broker(self):
        fragment = ET.fromstring(render_audit_policy(MASKING.read_text(encoding="utf-8")))
        self.assertIsNone(fragment.find(".//include-fragment"))
        vocabulary = fragment.find(".//set-variable[@name='gatewayPiiVocabulary']").get("value")
        self.assertEqual(vocabulary, json.dumps(json.loads(vocabulary), separators=(",", ":")))
        header = fragment.find("./set-header[@name='X-PII-Masking']")
        self.assertEqual(header.get("exists-action"), "delete")
        request = fragment.find(".//send-request")
        self.assertEqual(request.get("mode"), "new")
        self.assertEqual(request.get("response-variable-name"), "gatewayPiiMaskSpanResponse")
        self.assertEqual(request.findtext("./set-method"), "POST")
        headers = {header.get("name"): header.findtext("./value") for header in request.findall("./set-header")}
        self.assertEqual(headers, {"X-Core-Broker-Key": "{{core-credential-broker-secret}}", "Content-Type": "application/json"})
        self.assertEqual(len(fragment.findall(".//send-request")), 1)
        output = fragment.find(".//set-variable[@id='core-pii-masking-output']")
        self.assertEqual(output.get("name"), "gatewayPiiMaskBody")
        invalid_output = fragment.find(".//when/set-variable[@name='gatewayPiiMaskStatus'][@value='@(422)']")
        self.assertIsNotNone(invalid_output)

    def test_isolated_validation_exercises_production_extraction_and_receipts_at_separate_scopes(self):
        from validation.pii.policy import CONSUMPTION_POLICY_BYTES, LANGUAGE_AUDIENCE, masking_api_policy, masking_policy
        api = masking_api_policy()
        operation = masking_policy("fixture-language")
        for source in (api, operation):
            self.assertLessEqual(len(source.encode()), CONSUMPTION_POLICY_BYTES)
        extraction = ET.fromstring(api)
        request = ET.fromstring(operation)
        self.assertIsNotNone(extraction.find(".//set-variable[@id='core-pii-masking-prepare']"))
        self.assertIsNotNone(request.find(".//set-variable[@id='core-pii-masking-apply']"))
        self.assertIsNotNone(request.find(".//set-variable[@id='core-pii-masking-output']"))
        self.assertNotIn("core-credential-broker-secret", operation)
        send = request.find(".//send-request")
        self.assertEqual(send.find("./authentication-managed-identity").get("resource"), LANGUAGE_AUDIENCE)
        self.assertTrue(send.findtext("./set-url").endswith("/language/:analyze-text?api-version=2026-05-01"))

    def test_inference_table_and_resume_require_the_broker_policy(self):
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
    def test_validation_adapter_matches_broker_parameters_and_masks_returned_entities(self):
        from validation.pii.exercise import expected_mask
        from validation.pii.policy import masking_policy, pii_rules

        operation = ET.fromstring(masking_policy("fixture-language"))
        request = operation.findtext(".//send-request/set-body").strip()
        reply = operation.find(".//set-variable[@name='gatewayPiiMaskSpanReply']").get("value").strip()
        source = VALIDATION_ADAPTER.replace("__REQUEST__", request[2:-1]).replace("__REPLY__", reply[2:-1])
        text = "ABCDEFGHIJKLMNOP"
        tags = [
            {"category": "Age"}, {"category": "PersonType"}, {"category": "Quantity"},
            {"category": "DateTime", "type": "DateOfBirth"}, {"category": "Date"},
            {"category": "DateOfBirth"}, {"category": "ExpirationDate"}, {"category": "IPAddress"},
            {"category": "Numeric", "type": "Age"}, {"category": "Numeric", "type": "Quantity"},
            {"category": "Numeric", "type": "Number"},
            {"category": "Numeric"}, {"category": "Numeric", "type": "BankAccountNumber"},
            {"category": "Numeric", "type": "Unknown"}, {"category": "Unlisted", "type": "Age"},
            {"category": "PhoneNumber", "confidenceScore": 0.4},
        ]
        entities = [{**tag, "offset": index, "length": 1} for index, tag in enumerate(tags)]
        # 重なった保持範囲をマスク対象から差し引かない。
        entities.append({"category": "Email", "offset": 1, "length": 2})
        docs = [{"id": "0", "language": "en", "text": text}]
        result = run_fixture(source, {
            "request": {"schemaVersion": 1, "documents": docs},
            "response": {"kind": "PiiEntityRecognitionResults", "results": {
                "modelVersion": pii_rules.MODEL_VERSION, "errors": [],
                "documents": [{"id": "0", "warnings": [], "entities": entities}],
            }},
        })
        self.assertEqual(result["request"], {
            "kind": "PiiEntityRecognition", "analysisInput": {"documents": docs}, "parameters": pii_rules.PARAMETERS,
        })
        self.assertEqual({"loggingOptOut", "modelVersion", "stringIndexType"}, set(result["request"]["parameters"]))
        spans = [{"offset": index, "length": 1} for index in range(11, len(text))]
        spans.append({"offset": 1, "length": 2})
        self.assertEqual({"schemaVersion": 1, "documents": [{"id": "0", "spans": spans}]}, result["reply"])
        self.assertEqual("A**DEFGHIJK" + "*" * 5, expected_mask(text, entities))

    def test_masking_output_avoids_linq_grouping_type_rejected_by_apim(self):
        # Azure rejected the IGrouping returned from GroupBy during policy publication.
        self.assertNotRegex(read_expressions()["output"], r"\b(?:GroupBy|IGrouping)\b")

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_model_visible_schema_values_and_chat_search_location(self):
        def case(name, profile, body):
            return {"name": name, "profile": profile, "body": json.dumps(body), "reply": "marker-only"}

        field = {"type": "string", "examples": ["Name example"], "default": "one", "enum": ["one", "two"]}
        def response(keywords):
            schema = {"type": "object", "properties": {"choice": keywords}, "required": ["choice"]}
            return {"input": "test", "text": {"format": {"type": "json_schema", "name": "fixture", "schema": schema}}}

        chat = {"messages": [{"role": "user", "content": "hello"}], "web_search_options": {
            "search_context_size": "low", "user_location": {"type": "approximate", "approximate": {"city": "Name city"}}}}
        cases = [case("schema", "responses", response(field)), case("search", "chat", chat)]
        for key, value in {"enum": ["Name value"], "const": "Name fixed", "default": {"nested": "Name default"},
                           "x-fixture": {"argument": "Name data"}}.items():
            cases.append(case(key, "responses", response({**field, key: value})))
        observed = run_masking(cases)
        self.assertEqual(observed["schema"]["status"], 200)
        modified = observed["schema"]["output"]["text"]["format"]["schema"]
        self.assertEqual(modified["required"], ["choice"])
        self.assertEqual(modified["properties"]["choice"], {**field, "examples": ["**** example"]})
        self.assertEqual(observed["search"]["status"], 200)
        self.assertEqual(observed["search"]["output"]["web_search_options"]["user_location"]["approximate"]["city"], "**** city")
        for key in ("enum", "const", "default", "x-fixture"):
            self.assertEqual(observed[key]["status"], 422, key)
            self.assertNotIn("output", observed[key])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_complete_history_uses_one_broker_call_and_maps_results_by_id(self):
        data = {"input": [{"type": "message", "content": f"Name field {index}"} for index in range(832)]}
        history = [{"type": "message", "content": f"Name field {index}"} for index in range(4097)]
        tests = [{"name": "long", "profile": "responses", "body": json.dumps(data), "reply": "reverse"},
                 {"name": "dup", "profile": "responses", "body": json.dumps(data), "reply": "duplicate-id"},
                 {"name": "history", "profile": "responses", "body": json.dumps({"input": history}), "reply": "reverse"},
                 {"name": "limit", "profile": "chat", "body": json.dumps({"messages": history})}]
        observed = run_masking(tests)
        self.assertEqual(observed["long"]["status"], 200)
        request = observed["long"]["brokerRequest"]
        self.assertEqual(set(request), {"schemaVersion", "callerId", "documents"})
        self.assertEqual(request["callerId"], "subscription:synthetic")
        self.assertEqual(len(request["documents"]), 832)
        self.assertTrue(all(set(item) == {"id", "language", "text"} for item in request["documents"]))
        self.assertEqual(observed["long"]["output"]["input"][-1]["content"], "**** field 831")
        self.assertEqual(observed["dup"]["status"], 502)
        self.assertEqual(observed["history"]["status"], 200)
        self.assertEqual(observed["history"]["output"]["input"][-1]["content"], "**** field 4096")
        self.assertEqual(observed["limit"]["status"], 413)
        self.assertNotIn("brokerRequest", observed["limit"])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_responses_replays_large_text_and_tool_history_through_the_latest_question(self):
        history = []
        padding = "Synthetic history text. " * 88
        for turn in range(1100):
            call_id = f"call_synthetic_{turn}"
            text = f"Name turn {turn}. {padding}"
            history.extend([
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{text} question"}]},
                {"type": "function_call", "call_id": call_id, "name": "check_example",
                 "arguments": json.dumps({"query": f"{text} argument"})},
                {"type": "function_call_output", "call_id": call_id, "output": f"{text} result"},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"{text} answer"}]},
            ])
        history.append({"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": "Name final question"}]})
        options = {"model": "synthetic-model", "store": False, "stream": True}
        body = json.dumps({**options, "input": history}, separators=(",", ":"))
        self.assertGreater(len(body.encode("utf-8")), 8 * 1024 * 1024)
        result = run_masking([{"name": "replay", "profile": "responses", "body": body, "reply": "marker-only"}])["replay"]
        self.assertEqual(result["status"], 200)
        documents = result["brokerRequest"]["documents"]
        self.assertEqual(len(documents), 4401)
        self.assertEqual(len({document["id"] for document in documents}), len(documents))
        output = result["output"]
        output_history = output.pop("input")
        self.assertEqual(output, options)
        self.assertEqual(len(output_history), len(history))
        # Only synthetic text values contain the marker. Compare each item, including call IDs and arguments.
        for index, (original, masked) in enumerate(zip(history, output_history)):
            expected = json.loads(json.dumps(original).replace("Name", "****"))
            self.assertEqual(masked, expected, f"history item {index}")

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_masked_text_is_inserted_at_the_same_paths_before_forwarding(self):
        prompts = ["Name synthetic field " + str(index) for index in range(6)]
        samples = {
            "chat": {"model": "example-deployment", "stream": True, "messages": [
                {"role": "system", "content": prompts[0]},
                {"role": "user", "content": [{"type": "text", "text": value} for value in prompts[1:]]},
            ]},
            "responses": {"model": "example-deployment", "store": False,
                          "instructions": prompts[0], "input": prompts[1]},
            "prompt": {"model": "example-deployment", "n": 1, "prompt": prompts[0]},
        }
        observed = run_masking([{"name": name, "profile": name, "body": json.dumps(body)}
                                for name, body in samples.items()])
        for name, body in samples.items():
            with self.subTest(case=name):
                self.assertEqual(observed[name]["status"], 200)
                self.assertTrue(observed[name]["bodyRewritten"])
                self.assertEqual(observed[name]["bodyReads"], 1)
                request = observed[name]["brokerRequest"]
                suffix = "mask-response-spans" if name == "responses" else "mask-spans"
                self.assertEqual(observed[name]["brokerUrl"], "{{core-credential-broker-url}}/internal/pii/" + suffix)
                self.assertEqual(len(request["documents"]), {"chat": 6, "responses": 2, "prompt": 1}[name])
                self.assertEqual(request["schemaVersion"], 1)
                output = observed[name]["output"]
                self.assertEqual(output["model"], body["model"])
                self.assertNotIn("Name", json.dumps(output))
                self.assertIn(" synthetic field", json.dumps(output))
        self.assertEqual(observed["chat"]["output"]["messages"][1]["role"], "user")
        self.assertTrue(observed["chat"]["output"]["stream"])
        self.assertFalse(observed["responses"]["output"]["store"])
        self.assertEqual(observed["prompt"]["output"]["n"], 1)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_unprocessed_input_never_produces_a_model_request(self):
        sample = {"profile": "responses", "body": json.dumps({"input": "Name synthetic request"})}
        broker_failures = {"wrong-document-id": 502, "missing-document": 502, "wrong-version": 502,
                           "malformed-span": 502, "not-spans": 502, "invalid-json": 502, "no-response": 503,
                           "429": 503, "503": 503, "401": 502, "413": 413, "422": 422}
        unsupported = {
            "invalid-request-json": (400, {**sample, "body": "{"}),
            "compressed": (415, {**sample, "contentEncoding": "gzip"}),
            "non-json": (415, {**sample, "contentType": "text/plain"}),
        }
        cases = ({name: (status, {**sample, "reply": name}) for name, status in broker_failures.items()}
                 | unsupported)
        observed = run_masking([{"name": name, **case} for name, (_, case) in cases.items()])
        for name, (status, _) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(observed[name]["status"], status)
                self.assertNotIn("output", observed[name])
                self.assertEqual("brokerRequest" in observed[name], name in broker_failures)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_serialized_tool_arguments_remain_valid_or_stop_before_forwarding(self):
        call = {"type": "function_call", "id": "synthetic-item", "call_id": "synthetic-call",
                "name": "synthetic_tool", "arguments": json.dumps({"value": "Name synthetic value"})}
        body = json.dumps({"model": "synthetic-deployment", "input": [call]})
        observed = run_masking([{"name": name, "profile": "responses", "body": body, "reply": mode}
                                for name, mode in [("valid", "argument-value"), ("invalid", "normal")]])
        self.assertEqual(observed["valid"]["status"], 200)
        output = observed["valid"]["output"]["input"][0]
        self.assertEqual({key: output[key] for key in ("type", "id", "call_id", "name")},
                         {key: call[key] for key in ("type", "id", "call_id", "name")})
        self.assertEqual(json.loads(output["arguments"]), {"value": "**** synthetic value"})
        self.assertEqual(observed["invalid"]["status"], 422)
        self.assertNotIn("output", observed["invalid"])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_custom_tool_result_preserves_inventory_and_optional_image_when_masking_contact(self):
        contact = "sample@example.com"
        text = f"📦 Sample lot Q54321. Reserved: 1. Ordered: 2. Contact: {contact}."
        image = {
            "type": "input_image",
            "image_url": "data:image/png;base64," + base64.b64encode(png_blue()).decode("ascii"),
            "detail": "original",
        }
        offset = len(text[:text.index(contact)].encode("utf-16-le")) // 2
        controls = []
        expected = {}
        for media, images in (("text", []), ("mixed", [image])):
            for detection, spans in (("none", []), ("email", [{"offset": offset, "length": len(contact)}])):
                name = f"{media}-{detection}"
                item = {"type": "custom_tool_call_output", "call_id": "synthetic-tray",
                        "output": [{"type": "input_text", "text": text}, *images]}
                controls.append({"name": name, "profile": "responses", "body": json.dumps({"input": [item]}), "spans": spans})
                masked_text = text.replace(contact, "*" * len(contact)) if spans else text
                expected[name] = {"input": [{**item, "output": [{"type": "input_text", "text": masked_text}, *images]}]}

        results = run_masking(controls)
        self.assertEqual(results.keys(), expected.keys())
        for name, result in results.items():
            with self.subTest(control=name):
                self.assertEqual(result["status"], 200)
                self.assertEqual([doc["text"] for doc in result["brokerRequest"]["documents"]], [text])
                self.assertEqual(result["output"], expected[name])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_responses_accepts_larger_body_with_masking_still_enabled(self):
        image_url = "data:image/png;base64," + ("a" * (8 * 1024 * 1024))
        request = {"input": [{"type": "message", "content": [
            {"type": "input_image", "image_url": image_url}, {"type": "input_text", "text": "Name synthetic request"},
        ]}]}
        cases = [
            {"name": "responses", "profile": "responses", "body": json.dumps(request), "reply": "marker-only"},
            {"name": "chat", "profile": "chat", "body": json.dumps({
                "messages": [{"role": "user", "content": "Name synthetic request"}], "metadata": {"padding": image_url},
            })},
        ]
        result = run_masking(cases)
        self.assertEqual(result["responses"]["status"], 200)
        output = result["responses"]["output"]["input"][0]["content"]
        self.assertEqual(output[1]["text"], "**** synthetic request")
        self.assertEqual(output[0]["image_url"], image_url)
        self.assertEqual(len(result["responses"]["brokerRequest"]["documents"]), 1)
        self.assertEqual(result["chat"]["status"], 413)
        self.assertNotIn("brokerRequest", result["chat"])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_large_responses_text_is_inspected_through_the_last_fragment(self):
        text = "a" * (8 * 1024 * 1024) + "Name"
        request = {"input": text, "metadata": {"timestamp": "2030-04-02T11:07:00Z"}}
        result = run_masking([{"name": "large", "profile": "responses", "body": json.dumps(request),
                               "reply": "marker-only"}])["large"]
        self.assertEqual(result["status"], 200)
        documents = result["brokerRequest"]["documents"]
        self.assertGreater(len(documents), 1024)
        self.assertEqual(documents[-1]["id"], str(len(documents) - 1))
        self.assertTrue(documents[-1]["text"].endswith("Name"))
        self.assertEqual(result["output"], {**request, "input": text[:-4] + "****"})

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_long_inputs_are_split_with_overlap_and_preserve_text_when_no_entities_are_found(self):
        first = "2000-01-02 " + "a" * 4788
        body = {"input": first + "😀" + "b" * 200}
        observed = run_masking([{"name": "long", "profile": "responses", "body": json.dumps(body),
                                 "reply": "no-spans"}])["long"]
        self.assertEqual(observed["status"], 200)
        self.assertFalse(observed["bodyRewritten"])
        self.assertEqual(observed["output"], body)
        documents = observed["brokerRequest"]["documents"]
        self.assertEqual(len(documents), 2)
        self.assertEqual(documents[0]["text"], first)
        self.assertEqual(documents[1]["text"], first[-256:] + "😀" + "b" * 200)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_misaligned_spans_stop_the_request(self):
        sample = {"name": "split-surrogate", "profile": "responses", "body": json.dumps({"input": "ab😀def"}),
                  "spans": [{"offset": 3, "length": 1}]}
        result = run_masking([sample])[sample["name"]]
        self.assertEqual(result["status"], 502)
        self.assertNotIn("output", result)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_known_text_is_masked_with_new_fields_and_opaque_parts_present(self):
        parts = [
            {"type": "input_text", "text": "Name check", "extra": {"text": "Name metadata"}},
            {"type": "encrypted_content", "encrypted_content": "synthetic-opaque"},
            {"type": "input_image", "image_url": "https://example.com/image.png"},
            {"type": "new_text_part", "text": "Name additional"},
        ]
        item = {"type": "agent_message", "author": "/root", "recipient": "/root/fixture", "content": parts}
        request = {"input": [item], "new_setting": {"text": "Name metadata"},
                   "tools": [{"type": "new_tool", "description": "Name description", "data": "Name metadata"}]}
        observed = run_masking([{"name": "mixed", "profile": "responses", "body": json.dumps(request),
                                 "reply": "marker-only"}])["mixed"]
        self.assertEqual(observed["status"], 200)
        self.assertEqual([doc["text"] for doc in observed["brokerRequest"]["documents"]],
                         ["Name check", "Name additional", "Name description"])
        expected = {**request, "input": [{**item, "content": [{**parts[0], "text": "**** check"},
                    *parts[1:3], {**parts[3], "text": "**** additional"}]}],
                    "tools": [{**request["tools"][0], "description": "**** description"}]}
        self.assertEqual(observed["output"], expected)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_native_tool_discovery_and_search_history_inspect_text_and_preserve_structure(self):
        schema = {"type": "object", "properties": {"fixture": {"type": "string", "description": "Name detail"}},
                  "required": ["fixture"]}
        namespace = {"type": "namespace", "name": "fixture", "tools": [
            {"type": "function", "name": "tool", "parameters": schema}
        ]}
        body = {"client_metadata": {"fixture": "Name metadata"}, "prompt_cache_options": {"ttl": "24h"},
                "tools": [{"type": "web_search", "external_web_access": False}], "input": [
            {"type": "tool_search_call", "call_id": "call_test", "execution": "client", "arguments": {"query": "Name search"}},
            {"type": "tool_search_output", "call_id": "call_test", "execution": "client", "tools": [namespace]},
            {"type": "web_search_call", "action": {"type": "search", "queries": ["Name prior search"]}},
            {"type": "agent_message", "author": "fixture", "recipient": "all",
             "internal_chat_message_metadata_passthrough": {"turn_id": "synthetic-turn", "create_time": 100.5},
             "content": [{"type": "input_text", "text": "Name answer"}]},
        ]}
        sample = lambda name, body: {"name": name, "profile": "responses", "body": json.dumps(body)}
        passthrough = [
            {"input": [{"type": "message", "parameters": {"title": "Name field"}}]},
            {"input": [{"type": "message", "content": "Name", "data": {"role": "user"}}]},
            {"input": [{"role": "user", "content": "Name", "internal_chat_message_metadata_passthrough": {"payload": "Name"}}]},
            {"input": [{"type": "agent_message", "content": [{"type": "encrypted_content", "encrypted_content": "opaque"}]}]},
            {"input": [{"type": "compaction", "encrypted_content": "opaque"}]},
            {"input": [{"type": "tool_search_output", "execution": "other", "tools": []}]},
            {"input": "Name", "tools": [{"type": "web_search", "future_input": "Name"}]},
            {"input": "Name", "text": {"format": {"type": "text", "detail": "Name"}}},
            {"input": "Name", "response_format": {"type": "text", "future_input": "Name"}},
            {"input": "Name", "functions": [{"name": "ok", "future_input": "Name"}]},
            {"input": "Name", "tools": [{"type": "namespace", "name": "test", "tools": [{"type": "unknown"}]}]},
        ]
        result = run_masking([sample("valid", body)] + [sample(str(i), row) for i, row in enumerate(passthrough)])
        valid = result["valid"]
        self.assertEqual(valid["status"], 200)
        self.assertEqual(valid["output"]["client_metadata"]["fixture"], "**** metadata")
        self.assertEqual(valid["output"]["tools"], body["tools"])
        history = valid["output"]["input"]
        self.assertEqual(history[0]["arguments"], {"query": "**** search"})
        self.assertEqual(history[0]["execution"], "client")
        self.assertEqual(history[1]["tools"][0]["tools"][0]["parameters"]["required"], ["fixture"])
        self.assertEqual(history[1]["tools"][0]["tools"][0]["parameters"]["properties"]["fixture"]["description"], "**** detail")
        self.assertEqual(history[2]["action"]["queries"], ["**** prior search"])
        self.assertEqual(history[3]["content"][0]["text"], "**** answer")
        self.assertEqual(history[3]["internal_chat_message_metadata_passthrough"]["turn_id"], "synthetic-turn")
        for i, row in enumerate(passthrough):
            with self.subTest(case=i):
                self.assertEqual(result[str(i)]["status"], 200)
                if i in {0, 3, 4, 5}:
                    self.assertNotIn("brokerRequest", result[str(i)])
                    self.assertEqual(result[str(i)]["output"], row)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_exact_simple_iso_text_and_trusted_principal_are_sent(self):
        value = "2030-04-02T11:07:00Z"
        data = {"input": value, "metadata": {"callerId": "forged"}}
        cases = [{"name": "date", "profile": "responses", "body": json.dumps(data), "reply": "no-spans"},
                 {"name": "no-owner", "profile": "responses", "body": json.dumps(data), "caller": ""}]
        result = run_masking(cases)
        self.assertEqual(result["date"]["brokerRequest"]["documents"][0]["text"], value)
        self.assertEqual(result["date"]["brokerRequest"]["callerId"], "subscription:synthetic")
        self.assertEqual(result["no-owner"]["status"], 500)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_header_selection_after_authentication_does_not_read_the_body(self):
        cases = [
            ("chat-default", 200, {"profile": "chat"}),
            ("responses-default", 200, {"profile": "responses"}),
            ("prompt-default", 200, {"profile": "prompt"}),
            ("explicit-masking", 200, {"profile": "responses", "header": ["true"]}),
            ("unrelated-operation", 204, {}),
            ("unsupported-operation", 400, {"header": ["true"]}),
            ("unsupported-bypass", 400, {"header": ["false"]}),
            ("user-bypass", 204, {"profile": "chat", "header": ["false"], "body": "{"}),
            ("key-bypass", 204, {"profile": "chat", "header": ["false"], "body": "{", "method": "subscriptionKey"}),
            ("unrecognized-spelling", 400, {"profile": "chat", "header": ["TRUE"]}),
            ("empty-value", 400, {"profile": "chat", "header": [""]}),
            ("repeated-header", 400, {"profile": "chat", "header": ["true", "true"]}),
            ("comma-joined-header", 400, {"profile": "chat", "header": ["true,false"]}),
        ]
        observed = run_masking([{"name": name, **sample} for name, _, sample in cases])
        for name, status, _ in cases:
            with self.subTest(case=name):
                self.assertEqual(observed[name], {"status": status, "bodyReads": 0})
