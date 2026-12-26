#!/usr/bin/env python3
"""通知の配備と復旧に使う固定版を専用の非公開リポジトリへ取り込む。"""
import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.firewall_ca import ACR_API
from deployment.helpers.image_build import registry_generation
from deployment.helpers.registry_naming import registry_name
from deployment.lifecycle import run
from operations.common import OperationContext, OperationError


SOURCE = "ghcr.io/hrkd83/egakumi-notification-worker"
REPOSITORY = "notification-worker"
# https://github.com/hrkd83/egakumi/actions/runs/51886322569
IMAGE_DIGEST = "sha256:5843eee8059ddc3dac2a855a1d1c23eb7cadfff85230124c4e2dca6aa1da61ee"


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
    return registry_generation(item, {"registryId": registry, "registryServer": props["loginServer"]})


def _recorded(ctx, generation):
    """同名のACRを再作成した場合や他の版の記録では取り込みを省略しない。"""
    folder = ctx.output_path(ctx.workspace.state / "operations")
    for path in sorted(folder.glob("*-notification-image-import.json"), reverse=True):
        record = json.loads(ctx.output_path(path).read_text(encoding="utf-8"))
        if (record.get("kind") == "notification-image-import" and record.get("status") == "imported"
                and record.get("bypass") == "None" and record.get("repository") == REPOSITORY
                and record.get("digest") == IMAGE_DIGEST and record.get("registryGeneration") == generation):
            return True
    return False


def ensure(ctx, *, execute, deployed_at=None, restore=False):
    """呼出元の環境ロック内で実行。旧記録の環境では同じ版の配備日時も使える。"""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", IMAGE_DIGEST):
        raise OperationError("Check the pinned notification image")
    config = ctx.config
    if config["monitoring"]["notificationSettings"]["phase"] not in ("link", "live"):
        raise OperationError("Complete the domain link first")
    name = registry_name(config["resourceStem"])
    group = config["resourceGroupNames"]["svc"]
    subscription = config["subscriptionId"]
    registry = (f"/subscriptions/{subscription}/resourceGroups/{group}"
                f"/providers/Microsoft.ContainerRegistry/registries/{name}")
    options = ["--name", name, "--resource-group", group, "--subscription", subscription,
               "--output", "none", "--only-show-errors"]
    generation = _check(ctx, registry, "None")
    if not restore:
        if deployed_at and datetime.fromisoformat(deployed_at.replace("Z", "+00:00")) >= datetime.fromisoformat(
                generation["createdAt"].replace("Z", "+00:00")):
            return "reuse"
        if _recorded(ctx, generation):
            return "reuse"
    if not execute:
        return "import"
    # 取り込み後の記録保存が中断しても既存タグと競合させない。ジョブは常にダイジェストで参照する。
    tag = REPOSITORY + ":sha-" + IMAGE_DIGEST.removeprefix("sha256:") + "-" + uuid4().hex
    try:
        run(["az", "acr", "update", *options, "--allow-trusted-services", "true"], timeout=180)
        if _check(ctx, registry, "AzureServices") != generation:
            raise OperationError("Registry changed before import")
        run(["az", "acr", "import", *options, "--source", SOURCE + "@" + IMAGE_DIGEST, "--image", tag], timeout=600)
    finally:
        run(["az", "acr", "update", *options, "--allow-trusted-services", "false"], timeout=180)
        if _check(ctx, registry, "None") != generation:
            raise OperationError("Registry changed during import")
    ctx.record("notification-image-import", {"digest": IMAGE_DIGEST, "status": "imported", "bypass": "None",
                                            "repository": REPOSITORY, "registryGeneration": generation, "tag": tag})
    return "imported"


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--restore", action="store_true", help="イメージの欠落を確認した場合に同じ版を再取り込みする")
    parser.add_argument("--execute", action="store_true")
    try:
        args = parser.parse_args(argv)
        initial = OperationContext.load(args.config, runtime_root=args.runtime_root)
        with initial.locked():
            current = OperationContext.load(args.config, runtime_root=args.runtime_root)
            if (current.workspace != initial.workspace or current.config_path != initial.config_path
                    or current.config != initial.config or current.state != initial.state):
                raise OperationError("Deployment changed")
            status = ensure(current, execute=args.execute, restore=args.restore)
    except (Exception, KeyboardInterrupt):
        print(json.dumps({"status": "failed", "checkRegistryBypass": True}))
        return 1
    print(json.dumps({"status": status, "imageDigest": IMAGE_DIGEST}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
