"""合成 JSON を使った HTTP と WebSocket の入力検査。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import Mock

from pii_relay.masking import MaskError, mask_payload
from pii_relay.pii_reuse import PiiReuse, PiiUnavailable


SUBJECT = "subscription:synthetic"


class Detector:
    def __init__(self):
        self.batches = []

    def inspect(self, caller_id, documents, *, deadline, budget):
        self.batches.append(documents)
        result = []
        for _, text in documents:
            pos = text.find("sample")
            start = len(text[:pos].encode("utf-16-le")) // 2
            result.append([] if pos == -1 else [[start, 6]])
        return result


class MaskingTests(unittest.TestCase):
    def mask(self, body, profile="responses", backend=None, caller=SUBJECT):
        return mask_payload(body, profile, caller, backend or Detector(), deadline=monotonic() + 10)

    def test_rest_warmup_create_inject_and_replay(self):
        body = {
            "instructions": "sample", "client_metadata": {"field": "sample"},
            "input": [
                {"type": "agent_message", "content": [{"type": "input_text", "text": "sample"},
                                                       {"type": "input_image", "image_url": "sample"}],
                 "encrypted_content": "sample", "other": {"text": "sample"}},
                {"type": "function_call", "arguments": '{"test":"sample"}', "call_id": "sample"},
                {"type": "function_call_output", "output": "日本語sample", "call_id": "sample"},
                {"type": "tool_search_call", "arguments": {"custom": ["sample"]}},
                {"type": "additional_tools", "tools": [{"description": "sample"}]},
            ],
        }
        rest = self.mask(body)
        for field in ("instructions", "client_metadata"):
            self.assertNotIn("sample", str(rest[field]))
        first, call, result, search, tools = rest["input"]
        self.assertEqual(first["content"][0]["text"], "******")
        self.assertEqual(first["content"][1], body["input"][0]["content"][1])
        self.assertEqual((first["encrypted_content"], first["other"]["text"]), ("sample", "sample"))
        self.assertEqual(call["arguments"], '{"test":"******"}')
        self.assertEqual(call["call_id"], "sample")
        self.assertEqual(result["output"], "日本語******")
        self.assertEqual(search["arguments"]["custom"], ["******"])
        self.assertEqual(tools["tools"][0]["description"], "******")
        self.assertEqual(body["instructions"], "sample")
        for extra in ({"type": "response.create", "generate": False},
                      {"type": "response.create", "previous_response_id": "sample"},
                      {"type": "response.inject", "response_id": "sample"}):
            self.assertEqual(self.mask({**body, **extra}), {**rest, **extra})

    def test_tool_descriptions_examples_and_location(self):
        tool = {
            "description": "sample", "filters": {"allowed_domains": ["sample"]},
            "format": {"definition": "sample"}, "user_location": {"country": "sample"},
            "tools": [{"function": {"name": "sample", "description": "sample", "parameters": {
                "properties": {"sample": {"allOf": [{"items": {"examples": [{"x": "sample"}]}}]}},
                "required": ["sample"], "$ref": "sample"}}}],
        }
        masked = self.mask({"tools": [tool]})["tools"][0]
        self.assertEqual(masked["filters"]["allowed_domains"], ["******"])
        self.assertEqual(masked["format"]["definition"], "******")
        self.assertEqual(masked["user_location"]["country"], "******")
        signature = masked["tools"][0]["function"]
        self.assertEqual(signature["name"], "sample")
        self.assertEqual(signature["description"], "******")
        params = signature["parameters"]
        self.assertEqual(params["required"], ["sample"])
        self.assertEqual(params["$ref"], "sample")
        self.assertEqual(params["properties"]["sample"]["allOf"][0]["items"]["examples"], [{"x": "******"}])

    def test_chat_and_prompt_have_different_fields(self):
        chat = self.mask({"prediction": {"content": "sample"},
                          "web_search_options": {"user_location": {"approximate": {"region": "sample"}}},
                          "messages": [{"tool_calls": [{"function": {"arguments": '["sample"]'}}]},
                                       {"content": ["sample", {"text": "sample"}]}],
                          "response_format": {"json_schema": {"schema": {"title": "sample"}}}}, "chat")
        self.assertNotIn("sample", str(chat))
        prompt = self.mask({"prompt": "sample", "image": "sample", "client_metadata": {"x": "sample"}}, "prompt")
        self.assertEqual(prompt, {"prompt": "******", "image": "sample", "client_metadata": {"x": "******"}})

    def test_reject_schema_change_and_invalid_masked_arguments(self):
        for key in ("enum", "const", "default", "x-custom"):
            with self.assertRaises(MaskError) as exc:
                self.mask({"text": {"format": {"schema": {key: ["sample"]}}}})
            self.assertEqual(exc.exception.status_code, 422)
        with self.assertRaises(MaskError) as exc:
            self.mask({"input": [{"arguments": '{"x":1}'}]}, backend=Mock(inspect=Mock(return_value=[[[5, 1]]])))
        self.assertEqual(exc.exception.status_code, 422)

    def test_utf16_surrogates_and_overlap(self):
        for prefix in ("a" * 4797, "a" * 4799 + "😀", "a" * 4543 + "😀", "😀" * 2401):
            detector = Detector()
            text = prefix + "sample" + "あ" * 5000
            self.assertEqual(self.mask({"input": text}, backend=detector)["input"], text.replace("sample", "******"))
            self.assertTrue(all(lang == "ja" and len(part.encode("utf-16-le")) <= 9600
                                for lang, part in detector.batches[0]))

    def test_batch_boundary_and_shared_receipts(self):
        docs = {"input": [{"text": f"sample{i}"} for i in range(130)]}
        detector = Detector()
        self.assertNotIn("sample", str(self.mask(docs, backend=detector)))
        self.assertEqual(list(map(len, detector.batches)), [64, 64, 2])
        store = Mock(read_many=Mock(return_value={}))
        detect = Mock(side_effect=lambda docs, **kwargs: [[[0, 6]] for _ in docs])
        backend = PiiReuse(bytes(range(32)), "synthetic", store, detect)
        self.mask({"input": "sample"}, backend=backend)
        self.mask({"type": "response.create", "input": "sample"}, backend=backend)
        self.assertEqual(detect.call_count, 1)
        self.mask({"type": "response.inject", "input": "sample2"}, backend=backend)
        self.assertEqual(detect.call_count, 2)

    def test_timeout_incomplete_results_or_invalid_subject_stop_forwarding(self):
        for response in ([], [None], [[[1, 1]]], [[[99, 1]]]):
            with self.assertRaises(MaskError) as exc:
                self.mask({"input": "😀"}, backend=Mock(inspect=Mock(return_value=response)))
            self.assertEqual(exc.exception.status_code, 502)
        with self.assertRaises(MaskError) as exc:
            self.mask({"input": "sample"}, backend=Mock(inspect=Mock(side_effect=PiiUnavailable)))
        self.assertEqual(exc.exception.status_code, 503)
        for caller in ("", "subscription:", "user:invalid"):
            with self.assertRaises(MaskError) as exc:
                self.mask({"input": "sample"}, caller=caller)
            self.assertEqual(exc.exception.status_code, 403)
        with self.assertRaises(MaskError) as exc:
            mask_payload({"input": "sample"}, "responses", SUBJECT, Detector(), deadline=monotonic())
        self.assertEqual(exc.exception.status_code, 503)

    def test_six_independent_requests_share_one_backend(self):
        gate = Barrier(6, timeout=5)

        def detect(docs, **kwargs):
            gate.wait()
            return [[[0, 6]]]

        backend = PiiReuse(bytes(range(32)), "synthetic", Mock(read_many=Mock(return_value={})), detect)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda i: self.mask({"input": f"sample{i}"}, backend=backend), range(6)))
        self.assertEqual([v["input"] for v in results], [f"******{i}" for i in range(6)])
