#!/usr/bin/env python3
"""既存のGateway／Portal個別配備を使う。既定は計画、--executeで反映する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"

import argparse
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
from subprocess import SubprocessError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from operations.common import OperationContext, OperationError
from deployment.arm_response import DeploymentError
from deployment.helpers import responses_catalog


def _apply_locked_release(context, component, arguments, responses):
    """同じプロセスで保持中の運用ロックを個別配備へ引き継ぐ。"""
    if component == 'gateway':
        from deployment.deploy_gateway import main as deploy
    else:
        from deployment.deploy_portal import main as deploy

    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        status = deploy(arguments, _locked_workspace=context.workspace, _responses=responses)
    if status:
        raise OperationError("Application deployment stopped", exit_code=status)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--component", choices=("portal", "gateway", "all"), required=True)
    parser.add_argument("--image-digest", help="単体の既存イメージをsha256形式で指定する")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-empty-responses", action="store_true",
                        help="Responses 対応の配備が 0 件でも対象アプリに空の一覧を配布する")
    args = parser.parse_args(argv)
    if args.image_digest is not None and (
        args.component == "all" or not re.fullmatch(r"sha256:[0-9a-f]{64}", args.image_digest)
    ):
        parser.error("--image-digest requires one component and an immutable sha256 digest")

    context = None
    completed = []
    current = None
    try:
        context = OperationContext.for_deployment(args.config)
        names = ("gateway", "portal") if args.component == "all" else (args.component,)
        with context.locked() if args.execute else nullcontext():
            responses = None
            if args.execute and args.component == 'all' and responses_catalog.uses_responses(context.config):
                # 一括配備中にモデルが増減しても両アプリに同じ一覧を配る。
                from deployment.lifecycle import ArmTransport
                responses = responses_catalog.read_models(context.config, context.state, ArmTransport(context.config),
                                                           allow_empty=args.allow_empty_responses)
            for current in names:
                arguments = ["--config", str(context.config_path), "--state-file", str(context.state_path)]
                if args.image_digest:
                    arguments.extend(("--image-digest", args.image_digest))
                if args.allow_empty_responses:
                    arguments.append("--allow-empty-responses")
                if args.execute:
                    arguments.append("--execute")
                context.record("release", {"status": "started", "component": current,
                                          "execute": args.execute, "completedComponents": completed.copy()})
                print(f"{'Applying' if args.execute else 'Planning'} {current} release...",
                      file=sys.stderr, flush=True)
                # 配備処理自身が保存する結果を正本とし、個別配備のstdoutは表示しない。
                if args.execute:
                    _apply_locked_release(context, current, arguments, responses)
                else:
                    script = context.workspace.repository / "scripts/deployment" / f"deploy_{current}.py"
                    context.run_cli([sys.executable, "-B", str(script), *arguments])
                completed.append(current)
            context.record("release", {"status": "completed" if args.execute else "planned",
                                      "component": args.component, "execute": args.execute,
                                      "completedComponents": completed})
        print(json.dumps({"status": "completed" if args.execute else "planned", "component": args.component}))
        return 0
    except (OperationError, DeploymentError, SubprocessError, OSError, ValueError, TypeError, KeyError) as error:
        code = getattr(error, "exit_code", 1)
        code = code if type(code) is int and 1 <= code <= 125 else 1
        if context is not None:
            try:
                context.record("release", {"status": "failed", "component": current,
                                          "execute": args.execute, "completedComponents": completed,
                                          "exitCode": code})
            except (OperationError, OSError, ValueError, TypeError):
                pass
        print("Application release stopped; inspect the protected operation and deployment records.", file=sys.stderr)
        return code


if __name__ == "__main__":
    raise SystemExit(main())
