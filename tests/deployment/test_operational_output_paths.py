"""運用補助の最終出力が私有領域・保護した外部workspaceだけへ保存されるか確認する。"""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from validation import coverage_client
from clients import credential_session_store
from clients import decision_client
from deployment.helpers import configuration, paths
from deployment.helpers.private_permissions import check_private_permissions
from tests.support.private_paths import directory_link
from clients import integration_client
from policy import render_apim_policy
from validation import waf_probe


class OperationalOutputPathTests(unittest.TestCase):
    """通信をせず、共通writerの保存境界と要求前の拒否を検証する。"""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.repository = self.base / "repository"
        self.repository.mkdir()
        self.original_parent = paths.private_parent
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        for module in (integration_client, coverage_client, decision_client,
                       credential_session_store, waf_probe, render_apim_policy, paths):
            self.patches.enter_context(patch.object(module, "private_parent", self.private_parent))

    def private_parent(self, target):
        return self.original_parent(target, self.repository)

    def writers(self):
        def decision_output(target):
            with decision_client.open_new(target) as evidence:
                evidence.write('{"succeeded": false}\n')

        writers = {
            "integration": lambda target: integration_client.private_write(target, "Synthetic result.\n"),
            "coverage": lambda target: coverage_client.private_bytes(target, b"Synthetic artifact.\n"),
            "decision": decision_output,
            "waf": lambda target: waf_probe._write(target, {"network_requests": 0}),
            "policy": lambda target: render_apim_policy.main(["--output", str(target)]),
        }
        if os.name != "nt":
            writers["session"] = lambda target: credential_session_store.FileSessionStore(target).write(
                {"synthetic": True}, expected_revision=0)
        return writers

    def test_diagnostic_store_requires_posix_locking_before_creating_any_files(self):
        target = self.repository / ".local/example/evidence/session.json"
        if os.name == "nt":
            with self.assertRaisesRegex(ValueError, "WSL or another POSIX environment"):
                credential_session_store.FileSessionStore(target)
        else:
            self.assertEqual(credential_session_store.FileSessionStore(target).path, target)
        self.assertEqual(list(self.repository.iterdir()), [])

    def test_final_outputs_are_owner_only_under_the_selected_private_root(self):
        with patch.object(render_apim_policy, "render_service_policy", return_value="<policies />"), \
                redirect_stdout(io.StringIO()):
            for name, write in self.writers().items():
                with self.subTest(writer=name):
                    target = self.repository / ".local/example/evidence" / (name + ".json")
                    write(target)
                    check_private_permissions(target)
                    check_private_permissions(target.parent, directory=True)

    def test_old_repository_output_locations_are_refused_without_creating_files(self):
        for name, write in self.writers().items():
            with self.subTest(writer=name):
                target = self.repository / ".state" / (name + ".json")
                with self.assertRaisesRegex(ValueError, "under .local or .azure"):
                    write(target)
        self.assertFalse((self.repository / ".state").exists())

    def test_existing_external_private_workspace_remains_usable(self):
        with patch.object(render_apim_policy, "render_service_policy", return_value="<policies />"), \
                redirect_stdout(io.StringIO()):
            for name, write in self.writers().items():
                with self.subTest(writer=name):
                    target = self.base / "private-workspace/evidence" / (name + ".json")
                    write(target)
                    check_private_permissions(target)

    def test_private_parent_symlinks_are_rejected_without_touching_the_target(self):
        outside = self.base / "outside"
        outside.mkdir()
        with directory_link(self.repository / ".local", outside):
            for name, write in self.writers().items():
                with self.subTest(writer=name):
                    with self.assertRaisesRegex(ValueError, "symbolic links|reparse points"):
                        write(self.repository / ".local/example/evidence" / (name + ".json"))
        self.assertEqual([], list(outside.iterdir()))

    def test_integration_refuses_old_output_before_reading_credentials_or_sending(self):
        with patch.object(sys, "argv", ["integration", "pii", "--url", "https://gateway.example.invalid",
                                       "--output", str(self.repository / ".state/result.json")]), \
                patch.object(integration_client, "auth_headers", side_effect=AssertionError("credential read")), \
                patch.object(integration_client, "rest_probe", side_effect=AssertionError("network request")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(2, integration_client.main())

    def test_coverage_refuses_old_artifact_before_credentials_or_sending(self):
        with patch.object(sys, "argv", ["coverage", "run", "tts", "--url", "https://gateway.example.invalid",
                                       "--output", str(self.repository / ".local/example/evidence/result.json"),
                                       "--artifact", str(self.repository / "outputs/audio.wav")]), \
                patch.object(coverage_client, "auth_headers", side_effect=AssertionError("credential read")), \
                patch.object(coverage_client, "probe", side_effect=AssertionError("network request")):
            with self.assertRaisesRegex(ValueError, "under .local or .azure"):
                coverage_client.main()
        self.assertFalse((self.repository / "outputs").exists())

    def test_waf_refuses_old_output_before_sending(self):
        case = SimpleNamespace(case_id="synthetic", category="synthetic", intent="synthetic",
                               path="/synthetic", target="gateway")
        with patch.object(waf_probe, "required_corpus", return_value=[case]), \
                patch.object(waf_probe, "run_probe", side_effect=AssertionError("network request")), \
                patch.object(waf_probe, "ThreadPoolExecutor", side_effect=AssertionError("network pool")), \
                patch.object(waf_probe.argparse.ArgumentParser, "error", side_effect=ValueError("output rejected")):
            with self.assertRaisesRegex(ValueError, "output rejected"):
                waf_probe.main(["--gateway-base-url", "https://gateway.example.invalid",
                                "--output", str(self.repository / ".state/waf.json")])

    def test_configuration_render_uses_the_protected_destination_and_refuses_legacy(self):
        config = {"resourceGroupNames": {}, "apiPublicationStatus": "configured"}
        target = self.repository / ".local/example/generated/configuration.json"
        with patch.object(configuration, "load_configuration", return_value=config), \
                patch.object(configuration, "build_bicep_configuration", return_value={"synthetic": True}), \
                patch.object(configuration.sys, "stderr", io.StringIO()), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, configuration.main(["render", "--config", "not-read.json", "--output", str(target)]))
            self.assertEqual(2, configuration.main([
                "render", "--config", "not-read.json", "--output",
                str(self.repository / "infra/main.parameters.json")]))
        self.assertEqual({"synthetic": True}, json.loads(target.read_text()))
        check_private_permissions(target)
        self.assertFalse((self.repository / "infra").exists())


if __name__ == "__main__":
    unittest.main()
