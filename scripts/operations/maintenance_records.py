#!/usr/bin/env python3
"""第17章以降の維持管理資料を専用の Azure Blob Storage に世代保存し、同じ環境に復元する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
from email.utils import formatdate
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import socket
import tempfile
from urllib.parse import urlencode
from uuid import UUID
from xml.etree import ElementTree

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.apim_generations import assert_current_instance, verify_state
from deployment.helpers.cleanup import CleanupError, _validate_state
from deployment.helpers.configuration import SECRET_VALUE_KEYS, _compose_configuration_source, normalize_configuration
from deployment.helpers.construction_services import MAINTENANCE, resource_id
from deployment.helpers.construction_storage import require_sealed
from deployment.helpers.credential_pools import physical_providers
from catalog.standard_apis import standard_publication_apis
from deployment.helpers.foundry_accounts import published_foundry_models
from deployment.helpers.foundry_receipt import publication_inventory
from deployment.helpers.paths import (LocalPaths, PRODUCT_NAME_MAX_LENGTH, REPOSITORY, RESOURCE_NAME_COMPONENT,
                                      STANDARD_CONFIG_DIRECTORY, STANDARD_CONFIG_PROFILES, private_parent)
from deployment.helpers.key_vault_naming import application_vault_origin
from deployment.helpers.portal_api_auth import SECRET
from deployment.helpers.private_permissions import check_private_permissions, protect_new_path
from deployment.lifecycle import ArmTransport, DeploymentError, run as azure_cli
from operations.common import OperationError, lock_environment
from operations.firewall_ca_shared import AzureHttp, STORAGE_API, STORAGE_AUDIENCE, SharedStateError, authorization


PARAMS = "params.local.json"
FOUNDATION = "state/latest.json"
REQUIRED = {PARAMS, FOUNDATION, "state/foundry-deployment.json",
            "state/gateway-deployment.json", "state/portal-deployment.json"}
FILES = REQUIRED | {"state/" + name + ".json" for name in (
    "credential-provider-federation", "public-dns", "ingress-bootstrap", "certificate-image-build",
    "gateway-audit-relay-build", "gateway-audit-index-build", "payload-audit-capture",
    "credential-broker-build", "gateway-api-source", "gateway-api-closed-stage",
    "pii-relay-build", "pii-app-deployment", "pii-rest-deployment", "pii-websocket-deployment",
    "portal-api-auth-key", "portal-build", "management-client-inventory",
)}
GENERATION = re.compile(r"maintenance-([0-9]{8})\.json")
MAX_BYTES = 64 * 1024 * 1024
SECRET_KEYS = {key.casefold() for key in SECRET_VALUE_KEYS} | {
    "apikey", "connectionstring", "refreshtoken", "privatekey", "subscriptionkey", "sastoken",
}


class RecordError(ValueError):
    """実値を含まない操作案内。"""


def _require(condition, message="構築記録の対象、必要なファイルと配備結果を確認してください。"):
    if not condition:
        raise RecordError(message)


def _object(pairs):
    value = {}
    for key, item in pairs:
        _require(key not in value and re.sub("[-_]", "", key.casefold()) not in SECRET_KEYS,
                 "重複した項目または秘密値の項目があるため停止しました。")
        value[key] = item
    return value


def _invalid_number(_text):
    raise ValueError("Invalid JSON number")


def _parse(data):
    value = json.loads(data, object_pairs_hook=_object, parse_constant=_invalid_number)
    _require(isinstance(value, dict))
    return value


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read(path):
    check_private_permissions(path)
    _require(path.stat().st_nlink == 1)
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    _require(len(data) <= MAX_BYTES)
    return data.decode("utf-8")


def _write(path, content, *, replace_marker=False):
    """既存世代や復元先を上書きしない。更新できるのは端末の世代メモだけ。"""
    check_private_permissions(path.parent, directory=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".maintenance-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            protect_new_path(temporary)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace_marker:
            temporary.replace(path)
        elif os.name == "nt":
            temporary.rename(path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _require(_read(path).encode("utf-8") == content, "書き込み後の照合に失敗しました。")


def _local_files(workspace):
    files = {}
    if workspace.checked(workspace.state).exists():
        check_private_permissions(workspace.state, directory=True)
    for name in sorted(FILES):
        path = workspace.checked(workspace.root / name)
        if path.exists():
            files[name] = _read(path)
    return files


def _validate(workspace, files):
    _require(REQUIRED <= files.keys() <= FILES)
    docs = {name: _parse(text) for name, text in files.items()}
    params = docs[PARAMS]
    # 復元先から外部の設定ファイルを参照しない。公開資材の標準プロファイルだけを合成する。
    profiles = {f"../../{STANDARD_CONFIG_DIRECTORY.as_posix()}/{name}.json" for name in STANDARD_CONFIG_PROFILES}
    _require(params.get("configFile") in profiles and params.get("environmentName") == workspace.environment)
    config = normalize_configuration(_compose_configuration_source(workspace.params, params))
    workspace.check_selection(config)
    assert_current_instance(config, workspace)
    foundation = docs[FOUNDATION]
    verify_state(config, foundation)
    _validate_state(config, foundation)
    inventory = publication_inventory(config, foundation, docs["state/foundry-deployment.json"])
    for name in ("state/gateway-deployment.json", "state/portal-deployment.json"):
        _require(docs[name].get("status") == "deployed" and docs[name].get("applicationReady") is True)
    _require(docs["state/portal-deployment.json"].get("publicHealthVerified") is True)
    apim = foundation["serviceResourceIds"]["apim"]
    for doc in docs.values():
        for key in ("subscriptionId", "tenantId", "resourceStem", "apimInstanceId"):
            if key in doc:
                _require(doc[key].casefold() == foundation[key].casefold())
        if "apimId" in doc:
            _require(doc["apimId"].casefold() == apim.casefold())
    if config.get("credentialProviders"):
        federation = docs["state/credential-provider-federation.json"]
        expected = {(row["name"], row["clientId"].casefold()) for row in physical_providers(config)}
        providers = federation["providers"]
        _require(federation["entraFederationVerified"] is True and federation["apimId"].casefold() == apim.casefold()
                 and federation["tenantId"].casefold() == config["tenantId"].casefold()
                 and len(providers) == len(expected)
                 and {(item["providerName"], item["clientId"].casefold()) for item in providers} == expected)
    models = published_foundry_models(config, inventory)
    selected = standard_publication_apis(config["apiDefinitions"], models)
    websocket = config["gateway"].get("responsesWebSocketEnabled")
    requires_relay = websocket or any("piiMasking" in op for api in selected for op in api["operations"])
    for stage in ("app", "rest", "websocket"):
        name = f"state/pii-{stage}-deployment.json"
        required = websocket if stage == "websocket" else requires_relay
        if required:
            receipt = docs.get(name, {})
            _require(receipt.get("stage") == stage and receipt.get("targetVerified") is True)
    api = config["portal"].get("apiAuthentication", {})
    key_name = "state/portal-api-auth-key.json"
    if api.get("enabled") or key_name in docs:
        key = docs[key_name]
        prefix = application_vault_origin(config["resourceStem"]) + "/secrets/" + SECRET + "/"
        _require(set(key) == {"subscriptionId", "tenantId", "resourceStem", "generation", "keyUrl", "status"}
                 and key["status"] == "ready" and re.fullmatch("[a-f0-9]{32}", key["generation"])
                 and re.fullmatch(re.escape(prefix) + "[a-f0-9]{32}", key["keyUrl"])
                 and (not api.get("keyVersion") or key["keyUrl"] == prefix + api["keyVersion"]))
    return config


def _account():
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"
    account = azure_cli(["az", "account", "show", "-o", "json"])
    _require(account.get("environmentName") == "AzureCloud" and account.get("user", {}).get("type") == "user",
             "対象のサブスクリプションを選び、Microsoft Entra ID の本人アカウントでサインインしてください。")
    return {"subscriptionId": str(UUID(account["id"])), "tenantId": str(UUID(account["tenantId"]))}


def _scope(config):
    return {name: config[name].casefold() for name in
            ("subscriptionId", "tenantId", "environmentName", "productName", "resourceStem")}


def _check_handoff_scope(config, handoff):
    _require(_scope(config) == _scope(handoff)
             and config["services"]["apimInstanceId"] == handoff["services"]["apimInstanceId"])


def _restore_target(workspace, product, account, transport):
    _require(isinstance(product, str) and len(product) <= PRODUCT_NAME_MAX_LENGTH
             and RESOURCE_NAME_COMPONENT.fullmatch(product), "復元する環境の製品名を指定してください。")
    stem = workspace.environment + "-" + product
    config = {**account, "environmentName": workspace.environment, "productName": product, "resourceStem": stem,
              "resourceGroupNames": {"maint": f"rg-{stem}-maint"}}
    resource = resource_id(config, MAINTENANCE)
    response = transport.request("GET", resource + "?api-version=2023-05-01")
    body = response.get("body") or {}
    _require(response.get("statusCode") == 200 and body["id"].casefold() == resource.casefold()
             and body["properties"]["publicNetworkAccess"] == "Disabled",
             "対象の維持管理用 Storage の所有と非公開設定を確認してください。")
    config["location"] = body["location"]
    return config


class _Blobs:
    """固定のコンテナーだけを対象にする。条件付き作成の失敗時は再送しない。"""

    def __init__(self, config, *, private):
        host = resource_id(config, MAINTENANCE).rsplit("/", 1)[1] + ".blob.core.windows.net"
        if private:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            _require(addresses and all(ipaddress.ip_address(row[4][0]).is_private for row in addresses),
                     "管理VMで維持管理用 Storage の Private Endpoint と DNS を確認してください。")
        auth = azure_cli(["az", "account", "get-access-token", "--subscription", config["subscriptionId"],
                          "--resource", STORAGE_AUDIENCE, "-o", "json"])
        _require(auth["subscription"].casefold() == config["subscriptionId"].casefold()
                 and auth["tenant"].casefold() == config["tenantId"].casefold())
        self.headers = authorization(auth["accessToken"])
        self.url = "https://" + host + "/maintenance"
        self.http = AzureHttp(use_proxy=not private)

    def _request(self, method, suffix, data=None):
        headers = {**self.headers, "x-ms-version": STORAGE_API, "x-ms-date": formatdate(usegmt=True)}
        if method == "PUT":
            headers.update({"If-None-Match": "*", "x-ms-blob-type": "BlockBlob", "Content-Type": "application/json"})
        try:
            status, _, body = self.http.request(method, self.url + suffix, headers=headers, body=data, limit=MAX_BYTES)
        except SharedStateError:
            raise RecordError("Blob 通信を確認できません。書き込み結果を確認してから再実行してください。") from None
        _require(status not in (409, 412), "別の世代保存と競合しました。最新世代を確認してください。")
        _require(status == (201 if method == "PUT" else 200),
                 "維持管理用 Blob の通信経路と本人のコンテナー権限を確認してください。")
        return body

    def latest(self):
        marker, newest = "", 0
        while True:
            query = {"restype": "container", "comp": "list"}
            if marker:
                query["marker"] = marker
            page = ElementTree.fromstring(self._request("GET", "?" + urlencode(query)))
            _require(page.tag == "EnumerationResults" and page.find("Blobs") is not None
                     and page.find("NextMarker") is not None)
            for blob in page.find("Blobs"):
                match = GENERATION.fullmatch(blob.findtext("Name") or "")
                _require(blob.tag == "Blob" and match and int(match[1]) > newest,
                         "維持管理用コンテナーの世代構成を確認してください。")
                newest = int(match[1])
            next_marker = page.findtext("NextMarker")
            if not next_marker:
                return newest
            _require(next_marker != marker)
            marker = next_marker

    def fetch(self, number):
        return self._request("GET", f"/maintenance-{number:08}.json").decode("utf-8")

    def create(self, number, data):
        self._request("PUT", f"/maintenance-{number:08}.json", data)


def _latest(workspace, store):
    number = store.latest()
    if not number:
        return None, {}
    record = _parse(store.fetch(number))
    checksum = record.pop("sha256")
    _require(set(record) == {"schemaVersion", "environment", "generation", "files"}
             and type(record["schemaVersion"]) is int and record["schemaVersion"] == 1
             and record["environment"] == workspace.environment
             and type(record["generation"]) is int and record["generation"] == number
             and hashlib.sha256(_encode(record)).hexdigest() == checksum
             and isinstance(record["files"], dict) and REQUIRED <= record["files"].keys() <= FILES
             and all(isinstance(value, str) for value in record["files"].values()),
             "保管した最新世代の形式、対象環境と整合性を確認してください。")
    return {"generation": number, "sha256": checksum}, record["files"]


def _save(workspace, store, marker, latest, files, stored):
    if files == stored:
        return latest
    _require(marker == latest, "取得時の世代と保管先の最新世代が異なります。更新を調整してください。")
    if latest:
        previous = _parse(stored[FOUNDATION])
        current = _parse(files[FOUNDATION])
        _require(all(previous[key] == current[key] for key in
                     ("tenantId", "subscriptionId", "resourceStem", "apimInstanceId")))
    number = latest["generation"] + 1 if latest else 1
    record = {"schemaVersion": 1, "environment": workspace.environment, "generation": number, "files": files}
    record["sha256"] = hashlib.sha256(_encode(record)).hexdigest()
    data = _encode(record)
    _require(number < 10**8 and len(data) <= MAX_BYTES)
    store.create(number, data)
    saved, readback = _latest(workspace, store)
    _require(files == readback and saved["generation"] == number, "保存した世代の読み戻しに失敗しました。")
    return saved


def _operate(operation, workspace, account, transport, *, product=None, handoff=None):
    files = _local_files(workspace)
    path = workspace.checked(workspace.state / "maintenance-generation.json")
    marker = _parse(_read(path)) if path.exists() else None
    if operation == "restore":
        config = _restore_target(workspace, product, account, transport)
    else:
        config = _validate(workspace, files)
        _require(all(config[key].casefold() == value for key, value in account.items()),
                 "構築入力とサインイン中の対象が異なります。")
    if handoff is None:
        require_sealed(config, transport)
    else:
        _require(operation == "save")
        _check_handoff_scope(config, handoff)
    store = _Blobs(config, private=handoff is None)
    latest, stored = _latest(workspace, store)
    if operation == "save":
        latest = _save(workspace, store, marker, latest, files, stored)
    else:
        _require(latest is not None, "保管先に維持管理資料がありません。")
        if operation == "verify":
            _require(files == stored and marker == latest, "端末の資料と保管先の最新世代が一致しません。")
        elif operation == "restore":
            _require((marker is None or marker == latest) and files.items() <= stored.items(),
                     "既存の資料との差異があります。空の環境へ復元して照合してください。")
            target = _validate(workspace, stored)
            _require(_scope(target) == _scope(config) and target["location"] == config["location"])
            require_sealed(target, transport)
            # 全件の照合を終えてから、配備の入口となる params を最後に設置する。
            for name in sorted(stored.keys() - files.keys(), key=lambda item: (item == PARAMS, item)):
                dest = private_parent(workspace.checked(workspace.root / name), workspace.repository)
                _write(dest, stored[name].encode("utf-8"))
            _require(_local_files(workspace) == stored)
        else:
            raise RecordError("操作を選択してください。")
    if marker != latest:
        _write(path, _encode(latest), replace_marker=True)
    return latest["generation"]


_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OperationError, CleanupError,
           DeploymentError, ElementTree.ParseError, SharedStateError)


def validate_handoff(workspace, config) -> None:
    """一時許可を作成する前に構築記録をローカルだけで照合する。"""
    try:
        for folder in (workspace.root.parent, workspace.root):
            check_private_permissions(folder, directory=True)
        _check_handoff_scope(_validate(workspace, _local_files(workspace)), config)
    except RecordError:
        raise
    except _ERRORS:
        raise RecordError("維持管理資料の対象、保護権限と構築記録を確認してください。") from None


def prepare_handoff(workspace, config, transport) -> int:
    """構築の終了処理が対象 Storage と一時許可を確認し、環境ロックを保持した状態で呼ぶ。"""
    try:
        return _operate("save", workspace, _account(), transport, handoff=config)
    except RecordError:
        raise
    except _ERRORS:
        raise RecordError("維持管理資料の保存・照合に失敗しました。構築記録、権限、保管先を確認してください。") from None


def run(operation, workspace, *, product=None):
    with lock_environment(workspace):
        account = _account()
        return _operate(operation, workspace, account, ArmTransport(account), product=product)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "引数を確認してください。--help で使い方を表示できます。\n")


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("operation", choices=("save", "verify", "restore"))
    parser.add_argument("--environment", required=True)
    parser.add_argument("--product", help="restore 時の製品名")
    args = parser.parse_args(argv)
    if (args.operation == "restore") != (args.product is not None):
        parser.error("--product is required for restore only")
    try:
        generation = run(args.operation, LocalPaths(REPOSITORY, args.environment), product=args.product)
        print(f"{args.operation} 完了。維持管理資料の世代 {generation}")
        return 0
    except RecordError as error:
        print(str(error), file=sys.stderr)
    except _ERRORS:
        print("維持管理資料の操作を停止しました。環境、保護権限、排他と配備記録を確認してください。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
