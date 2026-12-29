#!/usr/bin/env python3
"""8-1 の検証済み送信ドメインだけを専用 ACS へ接続する。既定は読取のみ。"""
from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers import cleanup
from deployment.lifecycle import run
from operations.common import OperationContext, OperationError, poll_delay


TEMPLATE = Path(__file__).resolve().parents[2] / "infra/modules/monitoring/notification-email-link.bicep"
CHECKS = ("Domain", "SPF", "DKIM", "DKIM2")
PENDING = ("Accepted", "Creating", "Running", "Updating")
DEPLOYMENT_API = cleanup.API["deployments"]


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise OperationError("Invalid arguments")


def _inspect(ctx, settings):
    """監視 RG・ドメイン・既存リンクの現在の所属と設定をまとめて照合する。"""
    owned = cleanup._notification_mail(ctx.config, ctx.transport, require_history=False)
    if len(owned) < 2:
        raise OperationError("Missing notification domain")
    email = owned[-1]
    domain = email + "/domains/" + settings["domainName"]
    email_name = email.rsplit("/", 1)[1]
    acs_name = "acs-" + email_name.removeprefix("email-")
    acs = email.rsplit("/emailServices/", 1)[0] + "/communicationServices/" + acs_name
    username = settings.get("senderUsername", "DoNotReply")
    expected = [acs, domain, email]
    if username.casefold() != "donotreply":
        expected.insert(1, domain + "/senderUsernames/" + username)
    if owned != [domain, email] and owned != expected:
        raise OperationError("Unexpected partial link")
    registration = ctx.verify_resource(domain, cleanup.API["communication"],
                                       "Microsoft.Communication/emailServices/domains")
    props = cleanup._notification_properties(ctx.config, domain, "Microsoft.Communication/emailServices/domains",
                                             "global", registration)
    if props.get("provisioningState") != "Succeeded" or props.get("domainManagement") != "CustomerManaged":
        raise OperationError("Domain registration is not ready")
    states = props.get("verificationStates") or {}
    verified = sum((states.get(key) or {}).get("status") == "Verified" for key in CHECKS)
    if owned == expected:
        service = ctx.verify_resource(acs, cleanup.API["communication"], "Microsoft.Communication/communicationServices")
        if service["properties"].get("provisioningState") != "Succeeded":
            raise OperationError("Communication service is not ready")
    values = {
        "emailServiceName": email_name, "communicationServiceName": acs_name,
        "domainName": settings["domainName"], "dataLocation": settings["dataLocation"],
        "senderUsername": username, "tags": registration["tags"],
    }
    return values, verified, owned == expected


def _deployment(ctx, target, values, *, tracking=False, previous=None):
    """完了済みの配備は状態だけを読み、進行中と今回の結果に対して要求の一致を確認する。"""
    response = ctx.request("GET", target, DEPLOYMENT_API)
    if response["statusCode"] == 404:
        return None, response
    record = response.get("body") or {}
    props = record.get("properties") or {}
    if response["statusCode"] != 200 or not cleanup._same(record.get("id"), target):
        raise OperationError("Unconfirmed link deployment")
    if previous and _correlation(response) == previous:
        # PUT 直後に直前の完了記録が返っても、今回の要求の結果とは扱わない。
        return None, response
    status = props.get("provisioningState")
    if status not in (*PENDING, "Succeeded", "Failed", "Canceled"):
        raise OperationError("Unknown link deployment state")
    if status in PENDING or tracking:
        saved = props.get("parameters") or {}
        if (props.get("mode") != "Incremental" or set(saved) != set(values)
                or any(saved[key].get("value") != value for key, value in values.items())):
            raise OperationError("Unconfirmed link deployment inputs")
    return status, response


def _correlation(response):
    return ((response.get("body") or {}).get("properties") or {}).get("correlationId")


def _wait(ctx, target, values, response, *, previous=None):
    deadline = time.monotonic() + 900
    accepted = _correlation(response)
    while True:
        delay = poll_delay(response)
        if delay >= deadline - time.monotonic():
            raise OperationError("Link deployment remains unconfirmed")
        time.sleep(delay)
        status, response = _deployment(ctx, target, values, tracking=True, previous=previous)
        if status is not None and accepted and _correlation(response) != accepted:
            raise OperationError("The link deployment changed")
        if status == "Succeeded":
            return
        if status in ("Canceled", "Failed"):
            raise OperationError("Link deployment failed")


def _link(ctx, execute):
    config = ctx.config
    settings = config.get("monitoring", {}).get("notificationSettings") or {}
    if settings.get("phase") != "link":
        raise OperationError("Select the link phase")
    prefix = (cleanup._rg_id(config, "monitor") + "/providers/Microsoft.Resources/deployments/"
              + config["resourceStem"] + "-notification-")
    target = prefix + "link"
    values, verified, linked = _inspect(ctx, settings)
    result = {"status": "unverified", "verified": verified, "changed": False}
    if verified != len(CHECKS):
        return result
    status, response = _deployment(ctx, target, values)
    if linked and status not in PENDING:
        return {**result, "status": "linked"}
    if not execute:
        return {**result, "status": "pending" if status in PENDING else "ready"}
    previous = None
    if status not in PENDING:
        template = run(["az", "bicep", "build", "--file", str(TEMPLATE), "--stdout"], timeout=120)
        if not isinstance(template, dict) or set(template.get("parameters", {})) != set(values):
            raise OperationError("Unexpected link template")
        if _inspect(ctx, settings) != (values, verified, linked):
            raise OperationError("The link inputs changed")
        current, latest = _deployment(ctx, target, values)
        if current != status or _correlation(latest) != _correlation(response):
            raise OperationError("The link inputs changed")
        previous = _correlation(latest)
        body = {"properties": {"mode": "Incremental", "template": template,
                               "parameters": {k: {"value": v} for k, v in values.items()}}}
        response = ctx.request("PUT", target, DEPLOYMENT_API, body=body)
        if response["statusCode"] not in (200, 201, 202):
            raise OperationError("Link submission failed")
        result["changed"] = True
    _wait(ctx, target, values, response, previous=previous)
    if _inspect(ctx, settings) != (values, verified, True):
        raise OperationError("Link readback failed")
    return {**result, "status": "linked"}


def _run(args):
    initial = OperationContext.for_deployment(args.config, runtime_root=args.runtime_root)
    with initial.locked():
        current = OperationContext.for_deployment(args.config, runtime_root=args.runtime_root)
        if (current.workspace != initial.workspace or current.config_path != initial.config_path
                or current.config != initial.config or current.state != initial.state):
            raise OperationError("The selected deployment changed")
        result = _link(current, args.execute)
        if args.execute and result["status"] == "linked":
            current.record("notification-domain-link", result)
        return result


def main(argv=None) -> int:
    parser = _Parser(prog="link_notification_domain.py", description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path, help="対象環境の保護された構築入力")
    parser.add_argument("--runtime-root", type=Path, help="保護入力と状態を置く主チェックアウト")
    parser.add_argument("--execute", action="store_true", help="照合後にリンク用モジュールだけを増分配備する")
    try:
        result = _run(parser.parse_args(argv))
    except (Exception, KeyboardInterrupt):
        # Azure 応答、DNS 検証値、入力パス、宛先を含む例外は出力しない。
        print(json.dumps({"status": "failed"}))
        return 1
    print(json.dumps(result))
    return 0 if result["status"] in ("ready", "linked") else 1


if __name__ == "__main__":
    raise SystemExit(main())
