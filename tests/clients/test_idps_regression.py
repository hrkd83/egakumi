"""Check the benign IDPS fixtures and the acceptance criteria without Azure calls."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from validation import idps_regression as regression
from validation import idps_media_regression as media


class IdpsRegressionTests(unittest.TestCase):
    def test_corpus_crosses_every_input_category_with_three_operations(self):
        cases = regression.cases("corpus", models=(regression.COMPLETION_MODEL, "gpt-6-sol"))
        self.assertEqual(len({case.name for case in cases}), 3 * len(regression.TEXT_CASES))
        for name in regression.TEXT_CASES:
            paths = {case.path for case in cases if case.name.endswith("-" + name)}
            self.assertEqual(paths, {regression.CHAT, regression.RESPONSES, regression.EMBEDDINGS})
        for case in cases:
            if case.path in (regression.CHAT, regression.RESPONSES):
                self.assertFalse(case.body["store"])

    def test_sse_throttling_is_reported_even_with_a_successful_http_handshake(self):
        completed = (b'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
                     b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n')
        self.assertTrue(regression.sse_details(completed, "responses")["shapeValid"])
        throttled = (b'data: {"type":"response.failed","response":{"error":'
                     b'{"code":"rate_limit_exceeded"}}}\n\n')
        actual = regression.sse_details(throttled, "responses")
        self.assertFalse(actual["shapeValid"])
        self.assertEqual(actual["providerErrorCode"], "rate_limit_exceeded")

    def test_accepts_only_the_correct_embedding_count_and_dimensions(self):
        case = regression.embeddings("synthetic-embedding", ["alpha", "beta"])
        result = {"data": [{"index": i, "embedding": [0.1] * 1536} for i in range(2)]}
        self.assertTrue(regression.inspect(case, json.dumps(result).encode())[0]["shapeValid"])
        result["data"][1]["index"] = 0
        self.assertFalse(regression.inspect(case, json.dumps(result).encode())[0]["shapeValid"])

    def test_cohere_embedding_control_targets_a_published_model(self):
        case, = (case for case in regression.cases("controls") if case.kind == "cohere")
        definition = Path(__file__).resolve().parents[2] / "apps/foundry/model-capabilities.json"
        constraints = json.loads(definition.read_text(encoding="utf-8"))["operationModels"]["cohere-inference-v1"]
        self.assertIn(case.body["model"], constraints["cohere-embeddings"])

    def test_claude_tool_result_uses_the_corresponding_call_identifier(self):
        sent = []

        def send(case):
            sent.append(case)
            return {"status": "passed"}, {"call": {"type": "tool_use", "name": "lookup_demo_status",
                                                 "id": "toolu_synthetic", "input": {"project": "DEMO-42"}}}

        result = regression.claude_function_cases(send, "claude-synthetic")
        self.assertEqual([row["status"] for row in result], ["passed", "passed"])
        self.assertEqual(sent[1].body["messages"][-1]["content"][0]["tool_use_id"], "toolu_synthetic")

    def test_document_success_reads_the_public_result_shape(self):
        value = {"analyzeResult": {"apiVersion": "2024-11-30", "modelId": "prebuilt-read", "pages": [{}],
                                   "content": "SYNTHETIC\nLIBRARY TEST"}, "requestId": "synthetic"}
        self.assertEqual(media.document_result(media.Reply(200, {}), json.dumps(value).encode()), ("succeeded", 0))

    def test_flux_requests_use_the_published_path_and_matching_deployment(self):
        for variants, expected in ((("flex", "pro"), ("pro", "flex")),
                                   (("flex",), ("flex", "flex")), (("pro",), ("pro", "pro")), ((), ())):
            with self.subTest(variants=variants):
                probe = Mock()
                media.image_cases(probe, {"FLUX.2-" + variant for variant in variants})
                self.assertEqual(probe.json.call_count, len(expected))
                if not variants:
                    self.assertEqual([call.args[0] for call in probe.unavailable.call_args_list][-2:],
                                     ["flux-image-generate", "flux-image-edit"])
                    continue
                for call, variant, action in zip(probe.json.call_args_list, expected, ("generations", "edits"), strict=True):
                    self.assertEqual(call.args[1:], ("POST", f"/models/blackforestlabs/v1/flux-2-{variant}/{action}"))
                    self.assertEqual(call.kwargs["body"]["model"], "FLUX.2-" + variant)
                    self.assertEqual("input_image" in call.kwargs["body"], action == "edits")

    def test_curl_capture_accepts_multiline_header_json(self):
        output = (b'{}\n__EGAKUMI_MEDIA_CURL__\n{"http_code":200}\n'
                  b'{"content-type":["application/json"],\n"server":["synthetic"]}\n')
        with patch.object(media.shutil, "which", return_value="curl"), patch.object(media.subprocess, "run") as run:
            run.return_value = media.subprocess.CompletedProcess([], 0, stdout=output)
            response, body, _, code = media.Probe("https://gateway.example.com", {}, 15).send("GET", "/", {}, None)
        self.assertEqual((body, response.status, response.getheader("Content-Type"), code), (b"{}", 200, "application/json", 0))
