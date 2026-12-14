"""Exercise the management VM handoff with synthetic files and native permissions."""
from __future__ import annotations

import base64
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import REPOSITORY

from deployment.helpers.paths import LocalPaths, private_parent
from deployment.helpers.private_permissions import protect_new_path
from setup import management_vm_handoff_files as handoff


ENVIRONMENT = "alfa"
DOCUMENT = '{\r\n  "label": "合成データ"\r\n}\r\n'.encode()


class HandoffFilesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repository = Path(directory.name).resolve()
        self.workspace = LocalPaths(self.repository, ENVIRONMENT)

    def importer(self, artifact):
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv.pop(1)); "
            "from setup import management_vm_handoff_files as handoff; "
            "handoff.REPOSITORY = Path(sys.argv.pop(1)); raise SystemExit(handoff.main())"
        )
        return [sys.executable, "-I", "-B", "-c", code, str(REPOSITORY / "scripts"),
                str(self.repository), "import", "--environment", ENVIRONMENT, "--artifact", artifact]

    def test_pipe_import_preserves_bytes_and_rejects_a_different_retry(self):
        importer = self.importer("foundation")
        payload = base64.b64encode(DOCUMENT) + b"\r\n"
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = subprocess.run(importer, input=payload, capture_output=True, check=False)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
                self.assertEqual(handoff.read_artifact(self.workspace, "foundation"), DOCUMENT)
        different = base64.b64encode(b'{"label":"different synthetic content"}')
        result = subprocess.run(importer, input=different, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(different, result.stderr)
        self.assertEqual(handoff.read_artifact(self.workspace, "foundation"), DOCUMENT)

    def test_rejects_nonpipe_input_before_creating_the_runtime(self):
        source = self.repository / "synthetic-input.txt"
        source.write_bytes(base64.b64encode(DOCUMENT))
        with source.open("rb") as stream:
            result = subprocess.run(self.importer("params"), stdin=stream, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(self.workspace.root.exists())

    def test_foundry_receipt_is_transferred_separately_through_the_protected_pipe(self):
        foundation = self.importer("foundation")
        self.assertEqual(subprocess.run(foundation, input=base64.b64encode(DOCUMENT),
                                        capture_output=True, check=False).returncode, 0)
        destination = self.workspace.state / "foundry-deployment.json"
        self.assertFalse(destination.exists())

        receipt = b'{"status":"deployed","foundryModels":[],"skippedFoundryModels":[]}'
        transfer = subprocess.run(self.importer("foundry"), input=base64.b64encode(receipt),
                                  capture_output=True, check=False)
        self.assertEqual((transfer.returncode, transfer.stdout, transfer.stderr), (0, b"", b""))
        self.assertEqual(handoff.read_artifact(self.workspace, "foundry"), receipt)
        self.assertEqual(destination.read_bytes(), receipt)
        self.assertEqual(handoff.read_artifact(self.workspace, "foundation"), DOCUMENT)

    def test_rejects_unsupported_paths_without_echoing_the_argument(self):
        rejected = "../synthetic-foreign-file.json"
        result = subprocess.run(self.importer(rejected), input=b"", capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(rejected.encode(), result.stderr)
        self.assertFalse(self.workspace.root.exists())

    def test_rejects_a_destination_appearing_during_atomic_install(self):
        target = self.workspace.root / handoff.ARTIFACTS["federation"]
        prior = b'{"synthetic_conflict":true}'

        def race(source, destination):
            self.assertEqual(Path(source).read_bytes(), DOCUMENT)
            self.assertEqual(destination, target)
            target.touch(exist_ok=False)
            protect_new_path(target)
            target.write_bytes(prior)
            raise FileExistsError

        publisher, name = (Path, "rename") if os.name == "nt" else (os, "link")
        with mock.patch.object(publisher, name, autospec=True, side_effect=race):
            with self.assertRaises(handoff.HandoffFileError):
                handoff._install_artifact(self.workspace, "federation", DOCUMENT)
        self.assertEqual(handoff.read_artifact(self.workspace, "federation"), prior)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_rejects_unprotected_source_before_opening_the_artifact(self):
        target = private_parent(self.workspace.params, self.repository)
        target.write_bytes(DOCUMENT)
        if os.name != "nt":
            target.chmod(0o644)
        with mock.patch.object(Path, "open") as opened:
            with self.assertRaises(ValueError):
                handoff.read_artifact(self.workspace, "params")
        opened.assert_not_called()

    def test_rejects_a_link_at_the_fixed_artifact_path(self):
        target = private_parent(self.workspace.state / "public-dns.json", self.repository)
        other = self.repository / "synthetic-other.json"
        other.write_bytes(DOCUMENT)
        try:
            target.symlink_to(other)
        except OSError:
            self.skipTest("Creating symlinks is not available on this host")
        with self.assertRaises(ValueError):
            handoff.read_artifact(self.workspace, "public-dns")
        with self.assertRaises(ValueError):
            handoff._install_artifact(self.workspace, "public-dns", DOCUMENT)
        self.assertEqual(other.read_bytes(), DOCUMENT)

    def test_decoder_accepts_the_size_limit_and_rejects_invalid_payloads(self):
        head, tail = b'{"value":"', b'"}'
        maximum = head + b"a" * (handoff.MAX_ARTIFACT_BYTES - len(head) - len(tail)) + tail
        self.assertEqual(handoff._decode(base64.b64encode(maximum)), maximum)
        invalid = (base64.b64encode(maximum + b" "), base64.b64encode(b"[]"),
                   base64.b64encode(b'{"value":NaN}'), base64.b64encode(b'{"value":"\xff"}'),
                   base64.b64encode(DOCUMENT) + b"\n\n", b"e31=", b"not-base64")
        for index, payload in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(handoff.HandoffFileError):
                handoff._decode(payload)
