"""推論本文のマスキング判定と転送の境界を実ポリシー式で確認する。"""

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


POLICIES = REPOSITORY / "apps/api-gateway/policies"
MASKING = POLICIES / "fragments/request/core-pii-masking/core-pii-masking.xml"
REST = POLICIES / "api-templates/rest/rest.xml"
MODE = "X-PII-Masking"


CSHARP = r'''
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
public static class InferenceMaskingFixture {
    public static int Control(Context context) { __CONTROL__ }
    public static string Prepare(Context context) { __PREPARE__ }
    public static string RequestBody(Context context) { __REQUEST__ }
    public static string Apply(Context context) { __APPLY__ }
    public static bool Pending(Context context) { __PENDING__ }
    public static bool RetryLanguage(Context context) { __RETRY_LANGUAGE__ }
    public static bool CanSend(Context context) { __CAN_SEND__ }
    public static int Status(Context context) { __STATUS__ }
    public static int Timeout(Context context) { __TIMEOUT__ }
    public static string FailureSummary(Context context) { __FAILURE_SUMMARY__ }
    public static bool RewriteBody(Context context) { __REWRITE_BODY__ }
    public static string Output(Context context) { __OUTPUT__ }

    static JObject PlainObject(string raw) {
        return JsonConvert.DeserializeObject<JObject>(raw, new JsonSerializerSettings { DateParseHandling = DateParseHandling.None });
    }

    static void SendLanguage(Context context, JObject sample, JArray languageRequests) {
        var mode = languageRequests.Count >= ((int?)sample["successfulBatches"] ?? 0)
            ? ((string)sample["languageResult"] ?? "normal") : "no-entities";
        var planned = sample["languageResults"] as JArray;
        if (planned != null && languageRequests.Count < planned.Count) { mode = (string)planned[languageRequests.Count]; }
        var request = PlainObject(RequestBody(context));
        languageRequests.Add(request);
        var documents = new JArray(((JArray)request["analysisInput"]["documents"]).OfType<JObject>().Select(document => {
            var offset = mode == "argument-value" ? ((string)document["text"]).IndexOf("Name", StringComparison.Ordinal) : 0;
            var entities = sample["entities"]?.DeepClone() ?? new JArray(new JObject(
                new JProperty("category", "Email"), new JProperty("offset", offset), new JProperty("length", 4)));
            return new JObject(new JProperty("id", document["id"]), new JProperty("warnings", new JArray()),
                new JProperty("entities", entities));
        }));
        var errors = new JArray();
        if (mode == "wrong-document-id") { documents[0]["id"] = "other-document"; }
        if (mode == "missing-document") { documents.RemoveAt(0); }
        if (mode == "malformed-entity") { documents[0]["entities"][0]["offset"] = -1; }
        if (mode == "document-truncated") { ((JArray)documents[0]["warnings"]).Add(new JObject(new JProperty("code", "DocumentTruncated"))); }
        if (mode == "document-error") { errors.Add(new JObject(new JProperty("id", documents[0]["id"]))); }
        if (mode == "no-entities") {
            foreach (var document in documents.OfType<JObject>()) { document["entities"] = new JArray(); }
        }
        var version = mode == "wrong-version" ? "unknown-version" : "2026-05-01";
        var body = new JObject(new JProperty("kind", "PiiEntityRecognitionResults"),
            new JProperty("results", new JObject(new JProperty("modelVersion", version),
                new JProperty("errors", errors), new JProperty("documents", documents))));
        if (mode == "no-response") { context.Variables.Remove("gatewayPiiMaskLanguageResponse"); }
        else {
            context.Variables["gatewayPiiMaskLanguageResponse"] = new Response {
                StatusCode = mode == "throttled" ? 429 : (Int32.TryParse(mode, out var code) ? code : 200),
                Body = new Body { Data = body.ToString(Formatting.None) }
            };
        }
    }

    static void ProcessBody(Context context, JObject sample, JObject result) {
        var prepared = PlainObject(Prepare(context));
        var status = (int)prepared["status"];
        result["status"] = status;
        if (status != 200) { return; }
        context.Variables["gatewayPiiMaskPrepared"] = prepared.ToString(Formatting.None);
        var progress = new JObject(new JProperty("status", 200), new JProperty("next", 0), new JProperty("spans", new JArray()));
        var languageRequests = new JArray();
        result["languageRequests"] = languageRequests;
        var count = ((JArray)prepared["documents"]).Count;
        context.Variables["gatewayPiiMaskDocuments"] = count;
        context.Variables["gatewayPiiMaskDeadline"] = DateTime.UtcNow.AddSeconds((int?)sample["remainingSeconds"] ?? 150);
        context.Variables["gatewayPiiMaskProgress"] = progress.ToString(Formatting.None);
        context.Variables["gatewayPiiMaskRetryUsed"] = false;
        result["firstTimeout"] = Timeout(context);
        while (Pending(context)) {
            context.Variables["gatewayPiiMaskBatchSent"] = true;
            SendLanguage(context, sample, languageRequests);
            if (RetryLanguage(context)) {
                if ((bool?)sample["expireDuringBackoff"] == true) { context.Variables["gatewayPiiMaskDeadline"] = DateTime.UtcNow.AddSeconds(-1); }
                if (CanSend(context)) {
                    context.Variables["gatewayPiiMaskRetryUsed"] = true;
                    SendLanguage(context, sample, languageRequests);
                }
            }
            var previous = (int)progress["next"];
            progress = PlainObject(Apply(context));
            context.Variables["gatewayPiiMaskProgress"] = progress.ToString(Formatting.None);
            if ((int)progress["status"] == 200 && (int)progress["next"] <= previous) { throw new InvalidOperationException("Language response did not advance the masking progress"); }
            if ((int?)sample["expireAfterBatches"] == languageRequests.Count) {
                context.Variables["gatewayPiiMaskDeadline"] = DateTime.UtcNow.AddSeconds(-1);
            }
        }
        status = Status(context);
        result["status"] = status;
        if (status == 503) { result["failureSummary"] = PlainObject(FailureSummary(context)); }
        if (status != 200) { return; }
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
            context.Variables["gatewayDecision"] = new JObject(
                new JProperty("allowed", true), new JProperty("method", (string)sample["method"] ?? "user")).ToString(Formatting.None);
            var result = new JObject(new JProperty("status", Control(context)));
            if ((int)result["status"] == 200 && sample["body"] != null) { ProcessBody(context, sample, result); }
            result["bodyReads"] = context.Request.Body.Reads;
            seen[(string)sample["name"]] = result;
        }
        return seen.ToString(Formatting.None);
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
    for element in root.iter():
        prefix = element.get("id", "")
        if prefix.startswith("core-pii-masking-"):
            raw = (element.get("value") or element.text or "").strip()
            if raw.startswith("@{") and raw.endswith("}"):
                snippets[prefix.removeprefix("core-pii-masking-")] = raw[2:-1]
    rewrite = next(when for when in root.iter("when") if when.find("./set-variable[@id='core-pii-masking-output']") is not None)
    snippets["rewrite_body"] = "return " + single_expression(rewrite.get("condition")) + ";"
    snippets["timeout"] = "return " + single_expression(root.find(".//send-request").get("timeout")) + ";"
    recovery = root.find(".//retry[@id='core-pii-masking-language-retry']")
    snippets["retry_language"] = recovery.get("condition").strip()[2:-1]
    snippets["can_send"] = "return " + single_expression(recovery.find("./choose/when").get("condition")) + ";"
    snippets["failure_summary"] = root.findtext(".//trace[@source='core-pii-masking'][@severity='error']/message").strip()[2:-1]
    return snippets


def run_masking(cases):
    source = CSHARP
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
            "blackforest-images-v1.json": {"flux2-generate": "prompt"},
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

    def test_masking_fragment_strips_the_header_and_uses_only_a_configured_language_endpoint(self):
        fragment = ET.fromstring(render_audit_policy(MASKING.read_text(encoding="utf-8")))
        self.assertIsNone(fragment.find(".//include-fragment"))
        header = fragment.find("./set-header[@name='X-PII-Masking']")
        self.assertEqual(header.get("exists-action"), "delete")
        request = fragment.find(".//send-request")
        self.assertEqual(request.get("mode"), "new")
        self.assertEqual(request.get("response-variable-name"), "gatewayPiiMaskLanguageResponse")
        self.assertEqual(request.findtext("./set-url"), "__PII_MASKING_LANGUAGE_URL__")
        self.assertEqual(request.findtext("./set-method"), "POST")
        self.assertEqual(request.find("./authentication-managed-identity").get("resource"),
                         "https://cognitiveservices.azure.com")
        output = fragment.find(".//set-variable[@id='core-pii-masking-output']")
        self.assertEqual(output.get("name"), "gatewayPiiMaskBody")
        invalid_output = fragment.find(".//when/set-variable[@name='gatewayPiiMaskStatus'][@value='@(422)']")
        self.assertIsNotNone(invalid_output)

    def test_masking_output_avoids_linq_grouping_type_rejected_by_apim(self):
        # Azure rejected the IGrouping returned from GroupBy during policy publication.
        self.assertNotRegex(read_expressions()["output"], r"\b(?:GroupBy|IGrouping)\b")

    def test_batch_schedule_fits_the_document_limit_and_checks_deadline_before_each_send(self):
        fragment = ET.fromstring(render_audit_policy(MASKING.read_text(encoding="utf-8")))
        group = fragment.find(".//retry")
        pair = group.find("./retry")
        self.assertEqual((int(group.get("count")) + 1, int(pair.get("count")) + 1), (25, 2))
        for loop in (group, pair):
            self.assertEqual(loop.get("condition"), '@((bool)context.Variables["gatewayPiiMaskPending"])')
            self.assertEqual((loop.get("first-fast-retry"), loop.get("interval")), ("true", "1"))
        self.assertEqual([item.tag for item in pair], ["set-variable", "retry", "choose", "set-variable"])
        self.assertEqual((pair[0].get("name"), pair[0].get("value")), ("gatewayPiiMaskBatchSent", "@(false)"))
        self.assertEqual(pair[-1].get("name"), "gatewayPiiMaskPending")
        recovery = pair.find("./retry")
        self.assertEqual((recovery.get("count"), recovery.get("first-fast-retry"), recovery.get("interval")), ("1", "false", "1"))
        guard = recovery.find("./choose/when")
        self.assertIn("DateTime.UtcNow <", guard.get("condition"))
        consume = guard.find("./choose/when")
        self.assertEqual(consume.get("condition"), '@((bool)context.Variables["gatewayPiiMaskBatchSent"])')
        self.assertEqual(consume.find("./set-variable").get("name"), "gatewayPiiMaskRetryUsed")
        self.assertEqual([item.tag for item in guard], ["choose", "set-variable", "send-request"])
        self.assertEqual(guard[1].get("name"), "gatewayPiiMaskBatchSent")
        self.assertEqual(fragment.findall(".//send-request"), [guard[-1]])
        apply_guard = pair.find("./choose/when")
        self.assertEqual(apply_guard.get("condition"), consume.get("condition"))
        self.assertEqual(apply_guard.find("./set-variable").get("name"), "gatewayPiiMaskProgress")

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_many_batches_advance_once_and_stop_before_forwarding_on_failure(self):
        def body(count):
            return json.dumps({"input": [{"type": "message", "content": f"synthetic field {index}"} for index in range(count)]})

        request = {"profile": "responses", "body": body(250), "languageResult": "no-entities"}
        cases = [
            {"name": "maximum", **request},
            {"name": "overflow", **request, "body": body(251)},
            {"name": "deadline", **request, "expireAfterBatches": 2, "remainingSeconds": 7},
            {"name": "unavailable", **request, "successfulBatches": 2, "languageResult": "no-response"},
            {"name": "throttled", **request, "successfulBatches": 2, "languageResult": "throttled"},
        ]
        seen = run_masking(cases)
        accepted = seen["maximum"]
        self.assertEqual(accepted["status"], 200)
        self.assertEqual(accepted["output"], json.loads(request["body"]))
        self.assertEqual(accepted["firstTimeout"], 15)
        batches = [batch["analysisInput"]["documents"] for batch in accepted["languageRequests"]]
        self.assertEqual([len(batch) for batch in batches], [5] * 50)
        self.assertEqual([doc["id"] for batch in batches for doc in batch], list(map(str, range(250))))
        self.assertEqual(seen["overflow"]["status"], 413)
        self.assertNotIn("languageRequests", seen["overflow"])
        self.assertEqual(seen["deadline"]["firstTimeout"], 7)
        for name, attempts, reason in (("deadline", 2, "deadline"), ("unavailable", 4, "language-no-response"),
                                       ("throttled", 3, "language-http-error")):
            with self.subTest(case=name):
                self.assertEqual(seen[name]["status"], 503)
                self.assertEqual(len(seen[name]["languageRequests"]), attempts)
                self.assertNotIn("output", seen[name])
                expected = {"reason": reason, "completedDocuments": 10, "totalDocuments": 250, "languageRetryUsed": name == "unavailable"}
                if name == "throttled":
                    expected["languageStatus"] = 429
                self.assertEqual(seen[name]["failureSummary"], expected)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_transient_language_timeout_retries_the_same_batch_once_for_the_whole_request(self):
        body = {"input": [{"type": "message", "content": f"Name synthetic field {index}"} for index in range(250)]}
        request = {"profile": "responses", "body": json.dumps(body)}
        cases = [
            {"name": "last-batch", **request, "languageResults": ["normal"] * 49 + ["408", "normal"]},
            {"name": "another-timeout", **request, "languageResults": ["no-response", "normal", "504"]},
            {"name": "backoff-expired", **request, "languageResults": ["504"], "expireDuringBackoff": True},
            {"name": "repeated-timeout", **request, "languageResults": ["504", "408"]},
        ]
        seen = run_masking(cases)
        accepted = seen["last-batch"]
        self.assertEqual(accepted["status"], 200)
        self.assertTrue(all(item["content"] == f"**** synthetic field {index}" for index, item in enumerate(accepted["output"]["input"])))
        calls = accepted["languageRequests"]
        self.assertEqual(len(calls), 51)
        self.assertEqual(calls[49], calls[50])
        self.assertEqual([document["id"] for call in calls[:50] for document in call["analysisInput"]["documents"]],
                         list(map(str, range(250))))
        for name, attempts, completed, code, retried in (("another-timeout", 3, 5, 504, True),
                                                         ("backoff-expired", 1, 0, 504, False),
                                                         ("repeated-timeout", 2, 0, 408, True)):
            with self.subTest(case=name):
                result = seen[name]
                self.assertEqual(result["status"], 503)
                self.assertNotIn("output", result)
                self.assertEqual(len(result["languageRequests"]), attempts)
                if retried:
                    self.assertEqual(result["languageRequests"][0], result["languageRequests"][1])
                self.assertEqual(result["failureSummary"], {"reason": "language-http-error", "languageStatus": code,
                                                           "languageRetryUsed": retried, "completedDocuments": completed, "totalDocuments": 250})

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
                requests = observed[name]["languageRequests"]
                self.assertEqual([len(item["analysisInput"]["documents"]) for item in requests],
                                 {"chat": [5, 1], "responses": [2], "prompt": [1]}[name])
                for request in requests:
                    self.assertEqual(request["kind"], "PiiEntityRecognition")
                    self.assertEqual(request["parameters"], {"loggingOptOut": True, "modelVersion": "2026-05-01",
                                                              "stringIndexType": "Utf16CodeUnit"})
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
        language_failures = {"wrong-document-id": 502, "missing-document": 502, "wrong-version": 502,
                             "malformed-entity": 502, "no-response": 503, "throttled": 503,
                             "document-truncated": 413, "document-error": 422}
        unsupported = {
            "invalid-json": (400, {**sample, "body": "{"}),
            "compressed": (415, {**sample, "contentEncoding": "gzip"}),
            "attached-image": (415, {**sample, "body": json.dumps({"input": [{"role": "user", "content": [
                {"type": "input_image", "image_url": "https://example.com/image.png"}
            ]}]})}),
            "image-prompt-with-media": (415, {"profile": "prompt", "body": json.dumps({
                "prompt": "Name synthetic picture", "input_image": "https://example.com/image.png"
            })}),
        }
        cases = ({name: (status, {**sample, "languageResult": name}) for name, status in language_failures.items()}
                 | unsupported)
        observed = run_masking([{"name": name, **case} for name, (_, case) in cases.items()])
        for name, (status, _) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(observed[name]["status"], status)
                self.assertNotIn("output", observed[name])
                self.assertEqual(bool(observed[name].get("languageRequests")), name in language_failures)
                if name in language_failures:
                    self.assertEqual(len(observed[name]["languageRequests"]), 2 if name == "no-response" else 1)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_serialized_tool_arguments_remain_valid_or_stop_before_forwarding(self):
        call = {"type": "function_call", "id": "synthetic-item", "call_id": "synthetic-call",
                "name": "synthetic_tool", "arguments": json.dumps({"value": "Name synthetic value"})}
        body = json.dumps({"model": "synthetic-deployment", "input": [call]})
        observed = run_masking([{"name": name, "profile": "responses", "body": body, "languageResult": mode}
                                for name, mode in [("valid", "argument-value"), ("invalid", "normal")]])
        self.assertEqual(observed["valid"]["status"], 200)
        output = observed["valid"]["output"]["input"][0]
        self.assertEqual({key: output[key] for key in ("type", "id", "call_id", "name")},
                         {key: call[key] for key in ("type", "id", "call_id", "name")})
        self.assertEqual(json.loads(output["arguments"]), {"value": "**** synthetic value"})
        self.assertEqual(observed["invalid"]["status"], 422)
        self.assertNotIn("output", observed["invalid"])

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_long_inputs_are_split_with_overlap_and_preserve_text_when_no_entities_are_found(self):
        first = "2000-01-02 " + "a" * 4788
        body = {"input": first + "😀" + "b" * 200}
        observed = run_masking([{"name": "long", "profile": "responses", "body": json.dumps(body),
                                 "languageResult": "no-entities"}])["long"]
        self.assertEqual(observed["status"], 200)
        self.assertFalse(observed["bodyRewritten"])
        self.assertEqual(observed["output"], body)
        documents = observed["languageRequests"][0]["analysisInput"]["documents"]
        self.assertEqual(len(documents), 2)
        self.assertEqual(documents[0]["text"], first)
        self.assertEqual(documents[1]["text"], first[-256:] + "😀" + "b" * 200)

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_non_masked_categories_require_an_exact_category_match(self):
        visible = ("Person", "Organization", "JPMyNumberCorporate", "Date", "Age", "City", "State", "GPE", "Location",
                   "Airport", "URL", "SWIFTCode", "ABARoutingNumber", "SortCode")
        masked = ("Email", "PhoneNumber", "Address", "DateOfBirth", "person", "PersonType", "JPMyNumberPersonal",
                  "SyntheticUnknownCategory", None)
        body = {"input": "Name synthetic value"}
        samples = [{"name": f"case-{index}", "profile": "responses", "body": json.dumps(body),
                    "entities": [{"category": category, "offset": 0, "length": 4}]}
                   for index, category in enumerate(visible + masked)]
        samples.append({"name": "missing-category", "profile": "responses", "body": json.dumps(body),
                        "entities": [{"offset": 0, "length": 4}]})
        observed = run_masking(samples)
        for index, category in enumerate(visible + masked):
            with self.subTest(category=category):
                self.assertEqual(observed[f"case-{index}"]["status"], 200)
                self.assertEqual(observed[f"case-{index}"]["bodyRewritten"], category not in visible)
                expected = body if category in visible else {"input": "**** synthetic value"}
                self.assertEqual(observed[f"case-{index}"]["output"], expected)
        self.assertEqual(observed["missing-category"]["status"], 200)
        self.assertEqual(observed["missing-category"]["output"], {"input": "**** synthetic value"})

    @unittest.skipUnless(PWSH, "PowerShell with bundled Newtonsoft.Json is required")
    def test_masked_entity_hides_an_overlapping_span_in_either_order(self):
        body = json.dumps({"input": "ABCDEFGH"})
        visible = {"category": "URL", "offset": 1, "length": 6}
        masked = {"category": "Email", "offset": 3, "length": 3}
        observed = run_masking([{"name": name, "profile": "responses", "body": body, "entities": entities}
                                for name, entities in (("retained-first", [visible, masked]),
                                                       ("masked-first", [masked, visible]))])
        for name in observed:
            with self.subTest(case=name):
                self.assertEqual(observed[name]["status"], 200)
                self.assertEqual(observed[name]["output"], {"input": "ABC***GH"})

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
