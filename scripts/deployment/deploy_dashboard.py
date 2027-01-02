#!/usr/bin/env python3
"""配備済みの構成と照合し、Azure Monitor 組み込み Grafana の画面定義だけを配備する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"

import argparse
from copy import deepcopy
import json
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.apim_generations import assert_current_instance
from deployment.helpers.configuration import load_configuration
from deployment.helpers.dashboard_definition import build_dashboard
from deployment.helpers.dashboard_resources import BOARD_API, DashboardResourceError, board_id, discover
from deployment.helpers.paths import LocalPaths, REPOSITORY
from deployment.helpers.private_permissions import check_private_permissions
from deployment.lifecycle import ArmTransport, azure_preflight
from operations.common import lock_environment


class DashboardError(RuntimeError):
    """入力値や外部応答を含まない固定の停止理由。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "引数を確認してください。--help で使い方を表示できます。\n")


def _comparable(model):
    """Azure の管理情報と Canvas が表示幅ごとに再計算する座標だけを比較対象から外す。"""
    result = deepcopy(model)
    for key in ("id", "uid", "version"):
        result.pop(key, None)
    for panel in result.get("elements", {}).values():
        viz = panel.get("spec", {}).get("vizConfig", {})
        if viz.get("group") != "canvas":
            continue
        root = viz["spec"]["options"]["root"]
        for element in root.get("elements", []):
            for connection in element.get("connections", []):
                connection.pop("sourceOriginal", None)
                connection.pop("targetOriginal", None)
    return json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _read(transport, identifier):
    response = transport.request("GET", identifier + "?api-version=" + BOARD_API)
    body = response.get("body") or {}
    if (response["statusCode"] == 404 and body.get("error", {}).get("code") in
            ("ResourceNotFound", "DashboardDefinitionNotFound", "NotFound")):
        return None, None
    if (response["statusCode"] != 200
            or str(body.get("id")).casefold() != identifier.casefold()
            or str(body.get("type")).casefold() != "microsoft.dashboard/dashboards/dashboarddefinitions"
            or body.get("name") != "default"):
        raise DashboardError("画面定義の読み取りに失敗しました。第5章の配備先と閲覧権限を確認してください。")
    properties = body.get("properties")
    if not isinstance(properties, dict) or properties.get("provisioningState", "Succeeded") != "Succeeded":
        raise DashboardError("画面定義の処理が正常に完了していません。Azure の配備状態を確認してください。")
    try:
        model = json.loads(properties.get("serializedData"))
    except (TypeError, ValueError):
        model = None
    if not isinstance(model, dict):
        raise DashboardError("既存の画面定義を確認できません。ポータルで内容を確認してください。")
    headers = response.get("headers") or {}
    etag = next((v for k, v in headers.items() if k.lower() == "etag"), body.get("etag"))
    return _comparable(model), etag


def deploy(config: dict, transport: ArmTransport, *, execute: bool = False) -> dict:
    """画面定義と配備先を照合し、変更の有無とタブ・パネル・クエリの件数を返す。

    execute が真で差分がある場合に限り、子の画面定義を更新する。
    更新直前の競合や更新後の不一致は DashboardError で呼び出し側へ返す。
    """
    resources = discover(config, transport)
    parent = board_id(config)
    identifier = parent + "/dashboardDefinitions/default"
    before, etag = _read(transport, identifier)
    model = build_dashboard(config, resources)
    counts = {
        "tabs": len(model["layout"]["spec"]["tabs"]),
        "panels": len(model["elements"]),
        "queries": sum(len(panel["spec"].get("data", {}).get("spec", {}).get("queries", []))
                       for panel in model["elements"].values()),
    }
    if model.get("title") != parent.rsplit("/", 1)[-1]:
        raise DashboardError("生成した画面のタイトルが配備先ダッシュボードと一致しません。")
    if not all(counts.values()):
        raise DashboardError("監視対象のタブ、パネル、クエリを生成できませんでした。")
    desired = _comparable(model)
    action = "create" if before is None else "unchanged" if before == desired else "update"
    if execute and action != "unchanged":
        payload = {"properties": {"serializedData": json.dumps(
            model, ensure_ascii=False, separators=(",", ":"), allow_nan=False)}}
        # 環境ロックの外で行われるポータル編集も書き込み直前に確認する。
        if _read(transport, identifier) != (before, etag):
            raise DashboardError("確認中に画面定義が変わりました。計画を再実行してください。")
        headers = {"If-None-Match": "*"} if before is None else ({"If-Match": etag} if etag else None)
        response = transport.request("PUT", identifier + "?api-version=" + BOARD_API, payload, headers=headers)
        if response["statusCode"] not in (200, 201):
            raise DashboardError("画面定義の更新に失敗しました。権限と競合を確認し、計画を再実行してください。")
        if _read(transport, identifier)[0] != desired:
            raise DashboardError("反映後の画面定義が一致しません。計画を再実行してください。")
    return {"status": "verified" if execute else "planned", "action": action, **counts}


def main(argv: list[str] | None = None) -> int:
    """選択環境をロックし、計画または反映結果のみを標準出力に書く。"""
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path, help="選択環境の params.local.json")
    parser.add_argument("--execute", action="store_true", help="差分があれば反映し、読み戻して確認する")
    args = parser.parse_args(argv)
    failure = "選択環境、入力ファイルの権限、他の作業による環境ロックを確認してください。"
    try:
        path = args.config.expanduser().absolute()
        workspace = LocalPaths(REPOSITORY, path.parent.name)
        if path != workspace.params or workspace.checked(path) != workspace.params:
            raise DashboardError("選択環境の .local/<environment>/params.local.json を指定してください。")
        for directory in (workspace.root.parent, workspace.root):
            check_private_permissions(directory, directory=True)
        with lock_environment(workspace):
            check_private_permissions(workspace.checked(path))
            config = load_configuration(path)
            if config["environmentName"] != workspace.environment:
                raise DashboardError("入力ファイルの配置と対象環境が一致しません。")
            workspace.check_selection(config)
            if workspace.checked(workspace.state).exists():
                check_private_permissions(workspace.state, directory=True)
                for name in ("latest.json", "cleanup-postdown.json"):
                    record = workspace.checked(workspace.state / name)
                    if record.exists():
                        check_private_permissions(record)
            assert_current_instance(config, workspace)
            failure = "Azure CLI のログイン先と選択したサブスクリプションを確認してください。"
            azure_preflight(config)
            failure = "監視対象の配備状況と権限を確認し、計画を再実行してください。"
            report = deploy(config, ArmTransport(config), execute=args.execute)
    except (DashboardError, DashboardResourceError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        # Azure の応答やパス、入力を含む可能性がある外部例外は表示しない。
        print(failure, file=sys.stderr)
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
