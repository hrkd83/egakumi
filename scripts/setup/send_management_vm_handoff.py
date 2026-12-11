"""保護ファイル1件を、受取人が待機しているWindows管理VMへ送る。"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.paths import LocalPaths, REPOSITORY
from deployment.helpers.powershell_runtime import locate_powershell, powershell_environment
from deployment.lifecycle import ArmTransport, DeploymentError, _management_vm_id
from operations.common import OperationContext, OperationError, lock_environment, poll_delay
from setup.management_vm_handoff_files import ARTIFACTS, read_artifact


COMPUTE_API = "2024-11-01"
RELAY_ACK = "Management VM handoff acknowledged."
RECEIVER_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_PLAINTEXT = 512 * 1024
PROBE = b'{"handoffProbe":true}'


def parse_invitation(printed: str, artifact: str) -> dict:
    if len(printed) > 1024:
        raise ValueError("Invalid handoff invitation")
    value = json.loads(base64.b64decode(printed, validate=True))
    if (not isinstance(value, dict) or set(value) != {"id", "artifact", "modulus", "exponent"}
            or any(not isinstance(part, str) for part in value.values())
            or not RECEIVER_ID.fullmatch(value["id"]) or value["artifact"] != artifact
            or len(base64.b64decode(value["modulus"], validate=True)) != 256
            or not 1 <= len(base64.b64decode(value["exponent"], validate=True)) <= 4):
        raise ValueError("Invalid handoff invitation")
    return value


def encrypt_file(source: bytes, ticket: dict, environment: str) -> str:
    powershell = locate_powershell()
    command = [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
               str(Path(__file__).with_name("management-vm-handoff-crypto.ps1")), "-ProtectFromStdin"]
    payload = json.dumps({**ticket, "environment": environment,
                          "plaintext": base64.b64encode(source).decode("ascii")}).encode("ascii")
    result = subprocess.run(command, input=payload, capture_output=True, timeout=60,
                            env=powershell_environment(powershell), check=False)
    if result.returncode or not 1 <= len(source) <= MAX_PLAINTEXT:
        raise ValueError("Protected handoff encryption failed")
    encoded = result.stdout.strip().decode("ascii")
    if len(base64.b64decode(encoded, validate=True)) != len(source) + 284:
        raise ValueError("Protected handoff encryption produced an invalid payload")
    return encoded


def relay_script(receiver: str, ciphertext: str) -> str:
    if not RECEIVER_ID.fullmatch(receiver):
        raise ValueError("Invalid target pipe")
    binary = base64.b64decode(ciphertext, validate=True)
    if base64.b64encode(binary).decode("ascii") != ciphertext or not 285 <= len(binary) <= MAX_PLAINTEXT + 284:
        raise ValueError("Invalid encrypted handoff payload")
    # The ARM resource and VM Agent see ciphertext only. The receiver decrypts in the DBA session.
    return f"""$ErrorActionPreference = 'Stop'
$pipe = $null
try {{
    $data = [Convert]::FromBase64String('{ciphertext}')
    $pipe = [IO.Pipes.NamedPipeClientStream]::new('.', 'egakumi-handoff-{receiver}',
        [IO.Pipes.PipeDirection]::InOut, [IO.Pipes.PipeOptions]::Asynchronous,
        [Security.Principal.TokenImpersonationLevel]::Anonymous)
    $pipe.Connect(15000)
    $header = [BitConverter]::GetBytes([int]$data.Length)
    if (-not $pipe.WriteAsync($header, 0, $header.Length).Wait(25000) -or
        -not $pipe.WriteAsync($data, 0, $data.Length).Wait(25000)) {{ throw 'Write timed out.' }}
    $ack = [byte[]]::new(1)
    $received = $pipe.ReadAsync($ack, 0, 1)
    if (-not $received.Wait(60000) -or $received.Result -ne 1 -or $ack[0] -ne 1) {{
        throw 'The receiver did not acknowledge the file.'
    }}
    Write-Output '{RELAY_ACK}'
}} catch {{
    Write-Error 'The protected handoff was not acknowledged.' -ErrorAction Continue
    exit 1
}} finally {{
    if ($null -ne $pipe) {{ $pipe.Dispose() }}
}}
"""


def selected_vm(context: OperationContext, transport: ArmTransport) -> tuple[str, str]:
    vm_id = _management_vm_id(context.config)
    record = context.state["outputs"]["managementVm"]
    if str(record.get("id", "")).casefold() != vm_id.casefold():
        raise ValueError("The foundation record does not identify the selected management VM")
    response = transport.request("GET", f"{vm_id}?api-version={COMPUTE_API}", timeout=15)
    machine = response.get("body") or {}
    match = str(machine.get("id", "")).casefold() == vm_id.casefold()
    location = machine.get("location")
    properties = machine.get("properties") or {}
    os_disk = (properties.get("storageProfile") or {}).get("osDisk") or {}
    instance_id = record.get("vmId")
    if (response["statusCode"] != 200 or not match or location != context.config["location"]
            or not isinstance(instance_id, str) or not instance_id
            or str(properties.get("vmId", "")).casefold() != instance_id.casefold()
            or properties.get("provisioningState") != "Succeeded" or os_disk.get("osType") != "Windows"):
        raise ValueError("The live Windows management VM could not be verified")
    return vm_id, location


def run_relay(transport, vm_id: str, location: str, command_name: str, script: str,
              *, clock=time.monotonic, sleep=time.sleep) -> None:
    command = vm_id + "/runCommands/" + command_name
    endpoint = command + "?api-version=" + COMPUTE_API
    source = {"script": script}
    body = {"location": location, "properties": {"source": source, "asyncExecution": True,
             "timeoutInSeconds": 150, "treatFailureAsDeploymentFailure": True}}
    read_url = endpoint + "&$expand=instanceView"

    def read_command():
        response = transport.request("GET", read_url, timeout=15)
        if response["statusCode"] == 404:
            return None, response
        observed = response.get("body") or {}
        properties = observed.get("properties") or {}
        if (response["statusCode"] != 200 or str(observed.get("id", "")).casefold() != command.casefold()
                or properties.get("source") != source):
            raise ValueError("The selected handoff Run Command could not be verified")
        return properties, response

    existing, _ = read_command()
    if existing is not None:
        raise ValueError("The receiving invitation has already been used")
    start_uncertain = True
    try:
        response = transport.request("PUT", endpoint, body=body, timeout=25)
        start_uncertain = response["statusCode"] >= 500 or response["statusCode"] == 408
        if response["statusCode"] not in (200, 201, 202):
            raise ValueError("The handoff Run Command could not be started")
        deadline = clock() + 200
        while clock() < deadline:
            observed, response = read_command()
            if observed is not None:
                view = observed.get("instanceView") or {}
                state = view.get("executionState")
                provision = observed.get("provisioningState")
                if state in {"Failed", "TimedOut", "Canceled"} or provision == "Failed":
                    raise ValueError("The guest file handoff failed")
                if state == "Succeeded" and provision == "Succeeded":
                    if view.get("exitCode") != 0 or RELAY_ACK not in str(view.get("output", "")).splitlines():
                        raise ValueError("The guest file handoff was not acknowledged")
                    return
            sleep(min(max(1, poll_delay(response)), max(0, deadline - clock())))
        raise ValueError("Timed out waiting for the guest file handoff")
    finally:
        try:
            observed, response = read_command()
            if start_uncertain:
                # A missing response can precede visibility of an accepted PUT. Do not submit again.
                until = clock() + 15
                while observed is None and clock() < until:
                    sleep(min(max(1, poll_delay(response)), max(0, until - clock())))
                    observed, response = read_command()
            if observed is not None:
                deleted = transport.request("DELETE", endpoint, timeout=25)
                if deleted["statusCode"] not in (200, 202, 204, 404):
                    raise ValueError("Run Command deletion failed")
                deadline = clock() + 60
                while clock() < deadline:
                    observed, response = read_command()
                    if observed is None:
                        break
                    sleep(min(max(1, poll_delay(response)), max(0, deadline - clock())))
                else:
                    raise ValueError("Run Command is still present")
        except (DeploymentError, OperationError, ValueError, OSError, KeyError, TypeError) as error:
            raise ValueError("Run Command cleanup could not be verified") from error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--artifact", required=True, choices=(*ARTIFACTS, "probe"))
    args = parser.parse_args()
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"
    command_name = None
    try:
        workspace = LocalPaths(REPOSITORY, args.environment)
        ticket = parse_invitation(input("Paste the invitation shown in the management VM: ").strip(), args.artifact)
        with lock_environment(workspace):
            params = read_artifact(workspace, "params")
            foundation = read_artifact(workspace, "foundation")
            context = OperationContext.load(workspace.params)
            transport = ArmTransport(context.config)
            vm_id, location = selected_vm(context, transport)
            source = {"params": params, "foundation": foundation, "probe": PROBE}.get(args.artifact)
            if source is None:
                source = read_artifact(workspace, args.artifact)
            ciphertext = encrypt_file(source, ticket, args.environment)
            command_name = "egakumi-handoff-" + uuid4().hex
            run_relay(transport, vm_id, location, command_name, relay_script(ticket["id"], ciphertext))
    except (ValueError, OSError, KeyError, TypeError, EOFError, KeyboardInterrupt, RuntimeError,
            subprocess.SubprocessError):
        suffix = " Check the receiver and the temporary Run Command " + command_name if command_name else ""
        print("Protected handoff did not complete." + suffix, file=sys.stderr)
        return 1
    if args.artifact == "probe":
        print("Synthetic handoff acknowledged and temporary Run Command removed.")
    else:
        print("Protected file received and temporary Run Command removed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
