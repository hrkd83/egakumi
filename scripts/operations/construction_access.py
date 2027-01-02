#!/usr/bin/env python3
"""初期構築での一時接続と第18章の維持管理資料の移管を管理する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers import construction_services as services, construction_sql as sql
from deployment.helpers import construction_storage as storage
from deployment.helpers.fixed_nsg import verify_fixed_nsg_after_deployment
from deployment.helpers.private_permissions import check_private_permissions
from deployment.lifecycle import ArmTransport, run as azure_cli
from operations import maintenance_records
from operations.common import OperationContext


class AccessError(ValueError):
    """実環境の識別情報を含まない操作案内。"""


def _require(condition, message):
    if not condition:
        raise AccessError(message)


def _save(ctx, status, sources=None, **extra):
    data = {**sql.base_record(ctx.config), "status": status, **extra}
    if sources:
        data["sources"] = dict(sources)
    ctx.save_private(ctx.workspace.state / sql.RECORD, data, overwrite=True)
    return data


def _inspect(ctx, record):
    sources = record.get("sources", {})
    states = {"sql": sql.inspect(ctx.config, ctx.transport, sources.get("sql"))}
    for name in (*services.SERVICES, services.MAINTENANCE):
        states[name] = services.inspect_service(ctx.config, ctx.transport, name, sources.get(name))
    return states


def _closed(ctx):
    states = _inspect(ctx, {})
    _require(all(value == "closed" for value in states.values()),
             "一時許可が残っています。閉鎖状態を確認してください。")


def _release(ctx, record):
    """個別の回収失敗が他の許可の回収を妨げないようにする。"""
    sources = record.get("sources", {})
    pending = record.get("sqlPending") is True
    failed = []
    for name in (services.MAINTENANCE, "sql", *services.SERVICES):
        try:
            if name == "sql" and (pending or name in sources):
                sql.close(ctx.config, ctx.transport, sources.get(name))
            elif name in sources:
                services.close_service(ctx.config, ctx.transport, name, sources[name])
        except Exception:
            failed.append(name)
    if failed:
        raise AccessError("回収未確認の対象があります。記録を保持し close を再実行してください。" + ", ".join(failed))
    _closed(ctx)
    _save(ctx, "closed", sqlUsed=record.get("sqlUsed", False) or "sql" in sources)


def close_for_redeployment(ctx):
    """環境ロック内で、通常の構築中に開いた許可を基盤の再配備前に回収する。"""
    record = sql.read_record(ctx.workspace, ctx.config)
    if record["status"] in ("new", "closed", "finalized"):
        return
    _require(record["status"] == "open",
             "構築用アクセスの変更が中断されています。status で確認し、close で回収してください。")
    # 閉鎖後の記録保存だけが失敗した場合も再開できる。未知の規則は変更しない。
    states = _inspect(ctx, record)
    for name, state in states.items():
        _require(state == "closed" or (name in record["sources"] and state == "open"),
                 "構築記録と一時許可が一致しません。status で対象を確認してください。")
    print("再配備の前に、記録済みの構築用アクセスを回収します。", flush=True)
    _release(ctx, record)
    print("構築用アクセスを閉じました。作業PCから接続する場合は第5章 5-5 で再開してください。", flush=True)


def _plan_sources(ctx, requested, execute):
    """指定した対象にだけ共通リストを適用する。自動検出時のSQL接続は許可準備後に行う。"""
    configured = sql.configured_sources(ctx.config)
    if configured is not None:
        try:
            services.validate_selection(requested, configured)
        except ValueError:
            raise AccessError("sourceIps を確認してください。Foundry は /31 の展開後に100規則までです。") from None
        print(f"選択した対象に sourceIps の {len(configured)} 項目だけを許可します。")
        return configured
    if "sql" in requested:
        print("SQL は接続時に Azure SQL から送信元を確認します。")
    if any(name != "sql" for name in requested):
        print("HTTPS は専用 Blob の診断ログから送信元を確認します。", flush=True)
        if execute:
            return storage.observed_source(ctx.config, ctx.transport)
    return None


def _open(ctx, record, requested, execute):
    _require(record["status"] in ("new", "closed"), "一時許可の切替前に close を実行してください。")
    _closed(ctx)
    print("第05章の一時許可対象 " + ", ".join(requested))
    address = _plan_sources(ctx, requested, execute)
    if not execute:
        return
    sources = {}
    pending = False
    used = record.get("sqlUsed", False)
    try:
        if "sql" in requested:
            print("Azure SQL の接続を準備しています。", flush=True)
            _save(ctx, "opening", sqlPending=True, sqlUsed=used)
            pending = True
            sources["sql"] = sql.prepare_sources(ctx.config, ctx.transport)
            used = True
            _save(ctx, "opening", sources, sqlUsed=used)
            sql.allow(ctx.config, ctx.transport, sources["sql"])
            sql.check_databases(ctx.config, public=True, wait=True)
        for name in requested:
            if name != "sql":
                sources[name] = address
                _save(ctx, "opening", sources, sqlUsed=used)
                services.open_service(ctx.config, ctx.transport, name, address)
        _require(not storage.sealed(ctx.config, ctx.transport), "構築は既に終了しています。")
        _save(ctx, "open", sources, sqlUsed=used)
        print("構築用の一時許可を確認しました。長時間の中断前には close を実行してください。")
    except BaseException:
        if sources or pending:
            _release(ctx, {"sources": sources, "sqlPending": pending, "sqlUsed": used})
        raise


def _prepare_handoff(ctx, record, execute):
    states = _inspect(ctx, record)
    _require(states[services.MAINTENANCE] == "closed" and states["sql"] in ("open", "closed"),
             "移管の前に残存する一時許可を確認してください。")
    print("第18章の維持管理資料、保存先の保護、管理VMの通信規則を確認しています。", flush=True)
    maintenance_records.validate_handoff(ctx.workspace, ctx.config)
    storage.verify_store(ctx.config, ctx.transport)
    verify_fixed_nsg_after_deployment(ctx.config, ctx.transport)
    print("専用 Blob に保存し、読み戻し、一時許可の回収、公開経路の拒否確認、終了記録の作成を順に行います。")
    return _plan_sources(ctx, (services.MAINTENANCE,), execute)


def _finalize(ctx, record, execute):
    sources = dict(record.get("sources", {}))
    used = record.get("sqlUsed", False) or "sql" in sources
    try:
        finalized = storage.sealed(ctx.config, ctx.transport)
        if not finalized:
            _require(record["status"] != "finalized", "Azure と端末の終了記録を照合してください。")
            _require(record["status"] in ("new", "open", "closed"), "中断した処理を close で回収してください。")
            address = _prepare_handoff(ctx, record, execute)
            if not execute:
                return
            _require(not storage.sealed(ctx.config, ctx.transport), "構築は既に終了しています。")
            sources[services.MAINTENANCE] = address
            _save(ctx, "finalizing", sources, sqlUsed=used)
            services.open_service(ctx.config, ctx.transport, services.MAINTENANCE, address)
            storage.wait_for_access(ctx.config, allowed=True)
            generation = maintenance_records.prepare_handoff(ctx.workspace, ctx.config, ctx.transport)
            print(f"維持管理資料の世代 {generation} を保存し、読み戻して照合しました。", flush=True)
    finally:
        # 終了印の照会や移管前の検査に失敗した場合も、記録済みの許可を回収する。
        if execute and (sources or record.get("sqlPending")):
            print("構築用の一時許可を回収しています。", flush=True)
            _release(ctx, {**record, "sources": sources, "sqlUsed": used})
    if finalized:
        _closed(ctx)
        if execute and record["status"] != "finalized":
            _save(ctx, "finalized", completedAt=datetime.now(timezone.utc).isoformat())
        print("構築用アクセスは終了済みです。管理VMで維持管理資料を照合してください。")
        return
    storage.wait_for_access(ctx.config, allowed=False)
    if used:
        sql.check_databases(ctx.config, public=True, denied=True, wait=True)
    storage.seal(ctx.config, ctx.transport)
    _save(ctx, "finalized", completedAt=datetime.now(timezone.utc).isoformat())
    print("構築用アクセスを終了しました。管理VMで restore と verify を行い、移管を確認してください。")


def run(ctx, action, *, requested=(), execute=False, expect_denied=False):
    record = sql.read_record(ctx.workspace, ctx.config)
    if not execute and action in ("open", "close", "finalize"):
        print("計画のみです。Azure の設定と構築記録は変更しません。")
    if action == "close":
        # 終了印を読み取れない場合も各対象の回収は独立して試みる。
        print("記録にある一時許可だけを回収し、対象の閉鎖を確認します。")
        if execute and record["status"] in ("opening", "open", "finalizing"):
            _release(ctx, record)
        elif execute or record["status"] == "finalized":
            _closed(ctx)
        else:
            _inspect(ctx, record)
        return
    if action == "finalize":
        return _finalize(ctx, record, execute)
    finalized = storage.sealed(ctx.config, ctx.transport)
    if action == "status":
        states = _inspect(ctx, record)
        print("Azure の終了印", "あり" if finalized else "なし", "端末の記録", record["status"])
        for name, state in states.items():
            print(name, state)
        _require(all(state == ("open" if name in record.get("sources", {}) else "closed")
                     for name, state in states.items()) and record["status"] in ("new", "open", "closed", "finalized")
                 and (not finalized or all(state == "closed" for state in states.values()))
                 and (record["status"] != "finalized" or finalized),
                 "構築記録と実際の状態が一致しません。回収と終了記録を確認してください。")
        return
    if action == "check-sql":
        state = sql.inspect(ctx.config, ctx.transport, record.get("sources", {}).get("sql"))
        _require(state == "closed" or state == "open" and not expect_denied,
                 "SQL のネットワーク設定を確認してください。")
        if state == "open":
            sql.require_open(ctx.config, ctx.transport, sql.server_id(ctx.config))
        sql.check_databases(ctx.config, public=state == "open" or expect_denied, denied=expect_denied)
        print("両DBで公開経路の拒否を確認しました。" if expect_denied else "両DBで DBA 本人の接続を確認しました。")
        return
    _require(not finalized, "構築終了後の再公開はできません。管理VMを使用してください。")
    _require(record["status"] != "finalized", "Azure と端末の終了記録を照合してください。")
    if action == "open":
        _open(ctx, record, tuple(dict.fromkeys(requested)) or ("sql",), execute)
    else:
        raise AccessError("対象の操作を確認してください。")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "引数を確認してください。--help で使い方を表示できます。\n")


def main(argv=None):
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("open", "status", "check-sql", "close", "finalize"):
        command = commands.add_parser(name)
        command.add_argument("--config", required=True, type=Path)
        if name in ("open", "close", "finalize"):
            command.add_argument("--execute", action="store_true")
        if name == "open":
            command.add_argument("--service", choices=("sql", *services.SERVICES), action="append")
        if name == "check-sql":
            command.add_argument("--expect-denied", action="store_true")
    args = parser.parse_args(argv)
    try:
        os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"
        ctx = OperationContext.load(args.config)
        with ctx.locked():
            ctx = OperationContext.load(args.config)
            _require(ctx.config_path == ctx.workspace.params, "環境の params.local.json を指定してください。")
            for path in (ctx.config_path, ctx.state_path):
                check_private_permissions(path.parent, directory=True)
                check_private_permissions(path)
            account = azure_cli(["az", "account", "show", "-o", "json"])
            _require(account["id"].casefold() == ctx.config["subscriptionId"].casefold()
                     and account["tenantId"].casefold() == ctx.config["tenantId"].casefold()
                     and account["environmentName"] == "AzureCloud" and account["user"]["type"] == "user",
                     "対象サブスクリプションを選択し、作業者本人でサインインしてください。")
            ctx.transport = ArmTransport(ctx.config)
            run(ctx, args.action, requested=getattr(args, "service", None) or (),
                execute=getattr(args, "execute", False), expect_denied=getattr(args, "expect_denied", False))
        return 0
    except (AccessError, maintenance_records.RecordError) as error:
        print(str(error), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("構築用アクセスを確認できません。対象、権限、接続経路と診断ログを確認してください。", file=sys.stderr)
    if getattr(args, "execute", False):
        print("status で現物を確認し、許可が残る場合は close --execute で回収してください。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
