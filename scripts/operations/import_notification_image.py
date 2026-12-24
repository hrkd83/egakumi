#!/usr/bin/env python3
"""8-2 の公開済み通知イメージを専用のリポジトリへ取り込む。既定は読取のみ。"""
import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
import re
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.firewall_ca import ACR_API
from deployment.lifecycle import run
from operations.common import OperationContext, OperationError


SOURCE = "ghcr.io/hrkd83/egakumi-notification-worker"
REPOSITORY = "notification-worker"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise OperationError("Invalid arguments")


def _check(ctx, registry, bypass):
    config = ctx.config
    item = ctx.verify_resource(registry, ACR_API, "Microsoft.ContainerRegistry/registries")
    tags = item["tags"]
    props = item["properties"]
    if (tags.get("azd-product") != config["productName"]
            or tags.get("azd-env-name") != config["environmentName"] or tags.get("module") != "svc"
            or props.get("loginServer") != registry.rsplit("/", 1)[-1] + ".azurecr.io"
            or props.get("publicNetworkAccess") != "Disabled"
            or props.get("adminUserEnabled") is not False
            or props.get("anonymousPullEnabled") is not False
            or props.get("networkRuleBypassAllowedForTasks") is not False
            or props.get("networkRuleBypassOptions") != bypass
            or props.get("provisioningState") != "Succeeded"):
        raise OperationError("Check the selected private registry and network exceptions")


def _import(ctx, digest, execute):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise OperationError("Use the published digest")
    config = ctx.config
    if config["monitoring"]["notificationSettings"]["phase"] not in ("link", "probe", "standby", "live"):
        raise OperationError("Complete the domain link first")
    name = "acr" + config["resourceStem"].replace("-", "")
    group = config["resourceGroupNames"]["svc"]
    subscription = config["subscriptionId"]
    registry = (f"/subscriptions/{subscription}/resourceGroups/{group}"
                f"/providers/Microsoft.ContainerRegistry/registries/{name}")
    options = ["--name", name, "--resource-group", group, "--subscription", subscription,
               "--output", "none", "--only-show-errors"]
    _check(ctx, registry, "None")
    if not execute:
        return "ready"
    # Never overwrite a tag. Application jobs use the original manifest digest, not this retention tag.
    tag = REPOSITORY + ":sha-" + digest.removeprefix("sha256:")
    try:
        run(["az", "acr", "update", *options, "--allow-trusted-services", "true"], timeout=180)
        _check(ctx, registry, "AzureServices")
        run(["az", "acr", "import", *options, "--source", SOURCE + "@" + digest, "--image", tag], timeout=600)
    finally:
        run(["az", "acr", "update", *options, "--allow-trusted-services", "false"], timeout=180)
        _check(ctx, registry, "None")
    ctx.record("notification-image-import", {"digest": digest, "status": "imported", "bypass": "None"})
    return "imported"


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--execute", action="store_true")
    try:
        args = parser.parse_args(argv)
        initial = OperationContext.load(args.config, runtime_root=args.runtime_root)
        with initial.locked():
            current = OperationContext.load(args.config, runtime_root=args.runtime_root)
            if (current.workspace != initial.workspace or current.config_path != initial.config_path
                    or current.config != initial.config or current.state != initial.state):
                raise OperationError("Deployment changed")
            status = _import(current, args.digest, args.execute)
    except (Exception, KeyboardInterrupt):
        print(json.dumps({"status": "failed", "checkRegistryBypass": True}))
        return 1
    print(json.dumps({"status": status}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
