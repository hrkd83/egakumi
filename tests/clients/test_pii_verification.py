"""検証用 APIM の配備入力と専用中継のローカル処理を合成応答で確認する。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from validation.pii import exercise


SAMPLES = [("Email", {"text": "🍎 合成", "target": "合成", "language": "ja"}),
           ("Age", {"text": "Age 24", "target": "24", "language": "en"})]


def reply(*rows):
    return {"status": 200, "body": {"kind": "PiiEntityRecognitionResults", "results": {
        "modelVersion": exercise.pii_rules.MODEL_VERSION, "errors": [],
        "documents": [{"id": str(index), "warnings": [], "entities": [entity]}
                      for index, entity in reversed(list(enumerate(rows)))]}}}


class RelayVerificationTests(unittest.TestCase):
    def test_disposable_api_publishes_only_the_language_probe(self):
        writes = {}

        def request(arm, method, path, **kwargs):
            if method == "PUT":
                writes[path.split("?")[0]] = kwargs["body"]["properties"]
            return {"statusCode": 404 if method == "GET" else 200}

        with (patch.object(exercise, "gateway_target", return_value=("/fixture", "https://example.invalid")),
              patch.object(exercise, "arm_ok", side_effect=request), patch.object(exercise, "connect_gateway")):
            exercise.deploy_api(None, {"languageName": "synthetic-language"}, None)
        api = "/fixture/apis/" + exercise.TEST_API
        probe = api + "/operations/" + exercise.PROBE
        self.assertEqual(set(writes), {api, probe, probe + "/policies/policy",
                                      "/fixture/subscriptions/" + exercise.USERNAME})
        self.assertTrue(writes[api]["subscriptionRequired"])
        send, = ET.fromstring(writes[probe + "/policies/policy"]["value"]).findall(".//send-request")
        self.assertTrue(send.findtext("set-url").endswith(
            "/language/:analyze-text?api-version=" + exercise.pii_rules.API_VERSION))
        self.assertIsNotNone(send.find("authentication-managed-identity"))

    def test_local_relay_uses_utf16_and_preserves_numeric_age_in_document_order(self):
        gateway = Mock()
        gateway.post.return_value = reply({"offset": 3, "length": 2, "category": "Email"},
                                          {"offset": 4, "length": 2, "category": "Numeric", "type": "Age"})
        rows, output = exercise.batch_run(gateway, SAMPLES)
        gateway.post.assert_called_once_with(exercise.language_request([("ja", "🍎 合成"), ("en", "Age 24")]))
        self.assertEqual([row["policyCheck"] for row in rows.values()], ["passed", "passed"])
        self.assertEqual(rows["Email"]["afterMasking"], "🍎 **")
        self.assertEqual(rows["Age"]["afterMasking"], "Age 24")
        self.assertFalse(output["localOutput"]["store"])
        self.assertEqual(output["languageProbe"], gateway.post.return_value)

    def test_controls_and_rejected_language_reply(self):
        gateway = Mock()
        rows, output = exercise.batch_run(gateway, SAMPLES[:1], mask=False)
        gateway.post.assert_not_called()
        self.assertIsNone(output["languageProbe"])
        self.assertEqual(rows["Email"]["afterMasking"], "🍎 合成")
        for profile in ("chat", "prompt"):
            gateway.post.return_value = reply({"offset": 3, "length": 2, "category": "Email"})
            rows, _ = exercise.batch_run(gateway, SAMPLES[:1], profile=profile)
            self.assertEqual(rows["Email"]["afterMasking"], "🍎 **")
        gateway.post.return_value = reply({"offset": 3, "length": 8, "category": "Email"})
        rows, output = exercise.batch_run(gateway, SAMPLES[:1])
        self.assertEqual(rows["Email"]["policyCheck"], "not_observed")
        self.assertEqual(rows["Email"]["probeStatus"], 200)
        self.assertEqual(rows["Email"]["relayErrorStatus"], 502)
        self.assertIsNone(output["localOutput"])

    def test_rejects_other_runs_and_prior_verification_methods(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "results.json"
            report = exercise.verification_report(path, dict(SAMPLES), run_id="one")
            path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(exercise.VerificationError):
                exercise.verification_report(path, dict(SAMPLES), run_id="two")
            del report["verificationMethod"]
            path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(exercise.VerificationError):
                exercise.verification_report(path, dict(SAMPLES), run_id="one")
