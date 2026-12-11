"""管理VMへの転送結果と一時Run Commandの扱いを合成応答で確認する。"""
import base64
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from setup import send_management_vm_handoff as handoff


VM = "/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/example/providers/Microsoft.Compute/virtualMachines/example"
COMMAND_NAME = "egakumi-handoff-" + "a" * 32
COMMAND_ID = VM + "/runCommands/" + COMMAND_NAME
SCRIPT = "# Synthetic relay script"


def status(code, body=None):
    return {"statusCode": code, "body": body}


def command_view(state, output="", *, script=SCRIPT):
    return status(200, {"id": COMMAND_ID, "properties": {"source": {"script": script},
                        "provisioningState": "Succeeded", "instanceView": {
                            "executionState": state, "exitCode": 0, "output": output}}})


class SendManagementVmHandoffTests(unittest.TestCase):
    def test_invitation_matches_selected_artifact(self):
        value = {"id": "b" * 32, "artifact": "foundation",
                 "modulus": base64.b64encode(bytes(256)).decode(), "exponent": "AQAB"}
        encoded = base64.b64encode(json.dumps(value).encode()).decode()
        self.assertEqual(handoff.parse_invitation(encoded, "foundation"), value)
        with self.assertRaises(ValueError):
            handoff.parse_invitation(encoded, "params")

    def test_receipt_and_removal_are_read_back(self):
        completed = command_view("Succeeded", handoff.RELAY_ACK + "\r\n")
        transport = Mock()
        transport.request.side_effect = [status(404), status(201), completed, completed, status(202), status(404)]
        handoff.run_relay(transport, VM, "example-region", COMMAND_NAME, SCRIPT)
        self.assertEqual([item.args[0] for item in transport.request.call_args_list],
                         ["GET", "PUT", "GET", "GET", "DELETE", "GET"])
        request = transport.request.call_args_list[1].kwargs["body"]["properties"]
        self.assertEqual(request["source"], {"script": SCRIPT})
        self.assertNotIn("parameters", request)

    def test_missing_guest_ack_is_a_failure_even_when_arm_succeeded(self):
        completed = command_view("Succeeded")
        transport = Mock()
        transport.request.side_effect = [status(404), status(201), completed, completed, status(204), status(404)]
        with self.assertRaisesRegex(ValueError, "not acknowledged"):
            handoff.run_relay(transport, VM, "example-region", COMMAND_NAME, SCRIPT)
        self.assertEqual(transport.request.call_args_list[-2].args[0], "DELETE")

    def test_unexpected_source_is_not_overwritten_or_deleted(self):
        transport = Mock()
        transport.request.return_value = command_view("Succeeded", script="an unrelated synthetic script")
        with self.assertRaisesRegex(ValueError, "could not be verified"):
            handoff.run_relay(transport, VM, "example-region", COMMAND_NAME, SCRIPT)
        transport.request.assert_called_once()

    def test_cleanup_failure_is_not_reported_as_success(self):
        completed = command_view("Succeeded", handoff.RELAY_ACK)
        transport = Mock()
        transport.request.side_effect = [status(404), status(201), completed, completed, status(403)]
        with self.assertRaisesRegex(ValueError, "cleanup could not be verified"):
            handoff.run_relay(transport, VM, "example-region", COMMAND_NAME, SCRIPT)

    def test_uncertain_put_checks_delayed_registration_without_resubmitting(self):
        transport = Mock()
        late = command_view("Running")
        transport.request.side_effect = [status(404), handoff.DeploymentError("Synthetic lost response"),
                                         status(404), late, status(204), status(404)]
        with self.assertRaises(handoff.DeploymentError):
            handoff.run_relay(transport, VM, "example-region", COMMAND_NAME, SCRIPT, sleep=Mock())
        self.assertEqual([item.args[0] for item in transport.request.call_args_list],
                         ["GET", "PUT", "GET", "GET", "DELETE", "GET"])
