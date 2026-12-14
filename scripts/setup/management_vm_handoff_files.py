#!/usr/bin/env python3
"""Read or install one protected management VM handoff file without Azure access."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import base64
import binascii
import json
from pathlib import Path
import stat
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.paths import LocalPaths, REPOSITORY, private_parent
from deployment.helpers.private_permissions import check_private_permissions, protect_new_path
from operations.common import OperationError, lock_environment


ARTIFACTS = {
    "params": Path("params.local.json"),
    "foundation": Path("state/latest.json"),
    "foundry": Path("state/foundry-deployment.json"),
    "federation": Path("state/credential-provider-federation.json"),
    "public-dns": Path("state/public-dns.json"),
}
MAX_ARTIFACT_BYTES = 512 * 1024
MAX_ENCODED_BYTES = 4 * ((MAX_ARTIFACT_BYTES + 2) // 3)


class HandoffFileError(ValueError):
    """A fixed error message without paths or artifact content."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid management VM handoff arguments. Use --help.\n")


def _artifact_path(workspace: LocalPaths, artifact: str) -> Path:
    name = ARTIFACTS.get(artifact)
    if name is None:
        raise HandoffFileError("Select a supported management VM handoff artifact.")
    return workspace.checked(workspace.root / name)


def _reject_constant(_value: str):
    raise ValueError("Invalid JSON constant")


def _validate_document(content: bytes) -> None:
    if len(content) > MAX_ARTIFACT_BYTES:
        raise HandoffFileError("The management VM handoff artifact exceeds 512 KiB.")
    try:
        value = json.loads(content.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise HandoffFileError("The management VM handoff artifact must be a UTF-8 JSON object.") from None
    if not isinstance(value, dict):
        raise HandoffFileError("The management VM handoff artifact must be a UTF-8 JSON object.")


def read_artifact(workspace: LocalPaths, artifact: str) -> bytes:
    """Verify the protected path and read exactly one fixed JSON artifact."""
    path = _artifact_path(workspace, artifact)
    for directory in dict.fromkeys((workspace.root.parent, workspace.root, path.parent)):
        check_private_permissions(directory, directory=True)
    check_private_permissions(path)
    with path.open("rb") as stream:
        content = stream.read(MAX_ARTIFACT_BYTES + 1)
    _validate_document(content)
    return content


def _decode(content: bytes) -> bytes:
    # A PowerShell pipeline appends one line ending to the private transfer line.
    if content.endswith(b"\r\n"):
        content = content[:-2]
    elif content.endswith(b"\n"):
        content = content[:-1]
    if len(content) > MAX_ENCODED_BYTES:
        raise HandoffFileError("The encoded management VM handoff artifact exceeds the size limit.")
    try:
        decoded = base64.b64decode(content, validate=True)
    except binascii.Error:
        raise HandoffFileError("The management VM handoff requires one Base64 payload.") from None
    if base64.b64encode(decoded) != content:
        raise HandoffFileError("The management VM handoff requires one Base64 payload.")
    _validate_document(decoded)
    return decoded


def _require_identical(workspace: LocalPaths, artifact: str, content: bytes) -> None:
    if read_artifact(workspace, artifact) != content:
        raise HandoffFileError("The protected destination differs from the handoff artifact.")


def _install_artifact(workspace: LocalPaths, artifact: str, content: bytes) -> None:
    path = private_parent(_artifact_path(workspace, artifact), workspace.repository)
    if path.exists():
        _require_identical(workspace, artifact, content)
        return
    descriptor, name = tempfile.mkstemp(prefix=".management-handoff-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            protect_new_path(temporary)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Windows rename and POSIX link both fail if the destination appeared.
            if os.name == "nt":
                temporary.rename(path)
            else:
                os.link(temporary, path)
        except FileExistsError:
            _require_identical(workspace, artifact, content)
        else:
            check_private_permissions(path)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = _ArgumentParser(prog="management_vm_handoff_files.py", description=__doc__)
    parser.add_argument("operation", choices=("import",))
    parser.add_argument("--environment", required=True)
    parser.add_argument("--artifact", choices=ARTIFACTS, required=True)
    args = parser.parse_args(argv)
    try:
        workspace = LocalPaths(REPOSITORY, args.environment)
        # Decoded content only arrives from the receiver's private child-process
        # pipe. The adapter never includes it in output or command arguments.
        stdin = sys.stdin.buffer
        if not stat.S_ISFIFO(os.fstat(stdin.fileno()).st_mode):
            raise HandoffFileError("Transfer the management VM handoff payload through the private process pipe.")
        content = _decode(stdin.read(MAX_ENCODED_BYTES + 3))
        with lock_environment(workspace):
            _install_artifact(workspace, args.artifact, content)
        return 0
    except HandoffFileError as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValueError, OperationError):
        print("Management VM handoff stopped. Check the protected paths, their permissions, and the environment operation lock.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
