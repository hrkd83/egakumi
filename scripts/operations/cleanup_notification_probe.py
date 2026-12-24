#!/usr/bin/env python3
"""通知の受信と試験キューの未処理ゼロを確認後、手動待機中に試験専用資源だけを回収する。"""
from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers import cleanup
from operations.common import OperationContext, OperationError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse の既定エラーで入力ファイル名や誤って渡した値を表示しない。
        raise OperationError("Invalid arguments")


def _run(args):
    if not (args.execute and args.confirm_delivery and args.confirm_empty_queue):
        raise OperationError("Explicit confirmation is required")
    initial = OperationContext.load(args.config, runtime_root=args.runtime_root)
    with initial.locked():
        current = OperationContext.load(args.config, runtime_root=args.runtime_root)
        if (current.workspace != initial.workspace or current.config_path != initial.config_path
                or current.config != initial.config or current.state != initial.state):
            raise OperationError("The selected deployment changed")
        config = current.config
        if config.get("monitoring", {}).get("notificationSettings", {}).get("phase") != "standby":
            raise OperationError("The delivery job must be in standby")
        # 通信を初期化するとともに、両方の親RGと存続させる送信ジョブ・IDを照合する。
        stem = config["resourceStem"]
        current.verify_resource(cleanup._rg_id(config, "svc") + f"/providers/Microsoft.App/jobs/job-{stem}-mail",
                                cleanup.API["containerApps"], "Microsoft.App/jobs")
        identity_type = "Microsoft.ManagedIdentity/userAssignedIdentities"
        current.verify_resource(cleanup._rg_id(config, "monitor") + f"/providers/{identity_type}/id-{stem}-notify-send",
                                cleanup.API["identity"], identity_type)
        result = cleanup.cleanup_notification_probe(config, current.transport,
            delivery_confirmed=args.confirm_delivery, queue_empty=args.confirm_empty_queue)
        if result.get("status") != "absent":
            raise OperationError("Probe cleanup could not be confirmed")
        record = {"status": "absent", "phase": "standby"}
        for key in ("jobsRemoved", "assignmentsRemoved", "containersRemoved", "identitiesRemoved"):
            if type(result.get(key)) is not int or not 0 <= result[key] <= (2 if key == "assignmentsRemoved" else 1):
                raise OperationError("Invalid cleanup result")
            record[key] = result[key]
        current.record("notification-probe-cleanup", record)
        return record


def main(argv=None) -> int:
    """すべての確認は明示指定のみとし、エラー内容や入力値は出力しない。"""
    parser = _Parser(prog="cleanup_notification_probe.py", description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--runtime-root", type=Path, help="保護入力と状態を置く主チェックアウト")
    parser.add_argument("--execute", action="store_true", help="試験専用の資源を回収する")
    parser.add_argument("--confirm-delivery", action="store_true", help="最後の試験メールの送信成功と受信を確認済み")
    parser.add_argument("--confirm-empty-queue", action="store_true", help="試験キューに未処理・結果不明の送信がないことを確認済み")
    try:
        result = _run(parser.parse_args(argv))
    except (Exception, KeyboardInterrupt):
        print(json.dumps({"status": "failed"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
