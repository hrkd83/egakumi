"""API登録時に、空のAPI配列を標準APIへ展開する。

環境の正本と配備記録から接続先を決め、既存のモデル・CM設定を利用する。
この処理はメモリー内だけで完結し、入力ファイル・Azure資源・秘密値を扱わない。
公開paramsからは標準API正本を常用する。検証などの合成済み内部設定で
APIを明記した場合はその配列を使い、基盤用の空配列の意味を維持する。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re

from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.foundry_accounts import (
    DOCUMENT_ACCOUNT_KEY, ai_account_endpoint, ai_account_ids, ai_account_names, model_account, published_foundry_models,
)
from deployment.helpers.foundry_receipt import publication_inventory
from catalog.foundry_projection import project_foundry_apis
from catalog.model_capabilities import apply_model_capabilities


ROOT = Path(__file__).resolve().parents[2]
API_DEFINITION_DIRECTORY = ROOT / "apps/api-gateway/apis"
STANDARD_API_ORDER = (
    "openai-inference-v1", "pii-v1", "graph-profile-v1",
    "openai-embeddings-v1", "cohere-inference-v1", "openai-images-v1",
    "blackforest-images-v1", "azure-speech-v1", "openai-audio-v1",
    "microsoft-decision-v1", "openai-realtime-control-v1",
    "openai-realtime-ws-v1", "openai-realtime-observer-v1",
    "azure-voice-live-ws-v1", "azure-voice-live-webrtc-v1",
    "openai-live-control-v1", "openai-live-ws-v1", "openai-transcription-ws-v1",
)
# 配備対象はディレクトリ内のJSONです。一覧を別の正本にしません。
# 既存APIの出力順だけを維持し、新規ファイルは末尾へ名前順に追加します。
_API_POSITION = {name: index for index, name in enumerate(STANDARD_API_ORDER)}
DEFINITION_FILES = tuple(sorted(API_DEFINITION_DIRECTORY.glob("*.json"),
    key=lambda path: (_API_POSITION.get(path.stem, len(_API_POSITION)), path.name)))
STANDARD_API_NAMES = frozenset(path.stem for path in DEFINITION_FILES)
PLACEHOLDER = re.compile(r"__([A-Z][A-Z0-9_]+)__")

# 日本語の短い音声認識を標準とし、Voice Liveは独立したサービスのモデルを選ぶ。
# このモデル名はFoundryのモデル配備へ追加する指定ではない。
# Voice Liveのモデル・API版を選択した構成での受入条件は docs/testing/model-gateway-tests.md を参照。
# https://learn.microsoft.com/azure/ai-services/speech-service/voice-live
# https://learn.microsoft.com/azure/ai-services/speech-service/voice-live-webrtc
PUBLIC_BINDINGS = json.loads((ROOT / 'apps/api-gateway/public-bindings.json').read_text(encoding='utf-8'))['bindings']


def _same(actual, expected, label):
    """環境の公開識別子を照合し、別の配備記録を接続先に使わない。"""
    if not isinstance(actual, str) or actual.casefold() != expected.casefold():
        raise ValueError(label + " differs from the selected environment")


def _bindings(config, state):
    """AIサービスの名前とIDを照合し、アカウント別のURL差込み値を返す。"""
    if not isinstance(state, dict) or not isinstance(state.get("outputs"), dict):
        raise ValueError("Standard API publication requires a completed infrastructure deployment record")
    for key in ("subscriptionId", "tenantId", "resourceStem"):
        _same(state.get(key), config[key], "Infrastructure deployment " + key)
    outputs = state["outputs"]
    for actual in (state.get("resourceGroupNames"), outputs.get("resourceGroups")):
        if actual != config["resourceGroupNames"]:
            raise ValueError("Infrastructure deployment resource groups differ from the selected environment")
    _same(outputs.get("endpoints", {}).get("public", "").rstrip("/"),
          "https://" + config["gateway"]["publicHostName"], "Gateway endpoint")
    bindings = {}
    resource_ids = ai_account_ids(config)
    public_bindings = {"PUBLIC_HOST_NAME": config["gateway"]["publicHostName"], **PUBLIC_BINDINGS}
    for key, name in ai_account_names(config["resourceStem"]).items():
        resource_id = resource_ids[key]
        _same(outputs.get("names", {}).get(key), name, "AI account name")
        _same(outputs.get("services", {}).get(key), resource_id, "AI service ID")
        _same(state.get("serviceResourceIds", {}).get(key), resource_id, "AI cleanup ID")
        _same(outputs.get("endpoints", {}).get(key), ai_account_endpoint(key, name), "AI account endpoint")
        account_bindings = {} if key == DOCUMENT_ACCOUNT_KEY else _foundry_bindings(name, resource_id)
        bindings[key] = {**account_bindings, **public_bindings}
    return bindings


def _foundry_bindings(foundry_name, resource_id):
    cognitive = foundry_name + ".cognitiveservices.azure.com"
    openai = foundry_name + ".openai.azure.com"
    # Speechは同じFoundryのカスタムドメインを使い、APIMのMIと既存のPE経路で呼ぶ。
    # https://learn.microsoft.com/azure/ai-services/speech-service/rest-text-to-speech
    # https://learn.microsoft.com/azure/ai-services/speech-service/rest-speech-to-text-short
    return {
        "OPENAI_RESOURCE_BASE_URL": "https://" + openai,
        "SPEECH_RESOURCE_ID": resource_id,
        "SPEECH_TTS_BASE_URL": "https://" + cognitive + "/tts",
        "SPEECH_STT_BASE_URL": "https://" + cognitive + "/stt",
        "REALTIME_WS_BASE_URL": "wss://" + openai + "/openai/v1/realtime",
        "REALTIME_OBSERVER_WS_BASE_URL": "wss://" + openai + "/openai/v1/realtime",
        "LIVE_WS_BASE_URL": "wss://" + openai + "/openai/v1/live/sessions",
        "TRANSCRIPTION_WS_BASE_URL": "wss://" + openai + "/openai/v1/realtime",
        "VOICE_LIVE_WS_BASE_URL": "wss://" + cognitive + "/voice-live/realtime",
        "VOICE_LIVE_CALLS_WS_BASE_URL": "wss://" + cognitive + "/voice-live/realtime/calls",
    }


def _substitute(value, bindings):
    """公開テンプレートの差込み欄を解決し、未知の欄を残したまま公開しない。"""
    if isinstance(value, dict):
        return {key: _substitute(item, bindings) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, bindings) for item in value]
    if isinstance(value, str):
        def replace(match):
            name = match[1]
            if name not in bindings:
                raise ValueError("Standard API template contains an unsupported binding: " + name)
            return bindings[name]
        return PLACEHOLDER.sub(replace, value)
    return value


def _bind_api(source, bindings):
    """操作で宛先を明記したときは、そのアカウントのURLを使う。"""
    account = DOCUMENT_ACCOUNT_KEY if source["backendService"] == DOCUMENT_ACCOUNT_KEY else model_account(source)
    api = _substitute({key: value for key, value in source.items() if key != "operations"}, bindings[account])
    api["operations"] = [
        _substitute(operation, bindings[operation.get("backendOverride", {}).get("foundry", account)])
        for operation in source["operations"]
    ]
    return api


def load_api_definitions(path: Path) -> list[dict]:
    """1 API単位のJSON、定義ディレクトリ、明示的なAPI配列を読み込む。

    ディレクトリではファイル名とAPI名を一致させ、同名定義の混入を拒否する。
    モデル・ネットワーク・資格情報の共通設定は、この読込では扱わない。
    """
    path = Path(path)
    paths = sorted(path.glob("*.json")) if path.is_dir() else [path]
    definitions = []
    for file in paths:
        document = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(document, dict) and "name" in document:
            apis = [document]
        elif isinstance(document, dict):
            apis = document.get("apiDefinitions")
        else:
            apis = document
        if not isinstance(apis, list) or any(not isinstance(api, dict) or not api.get("name") for api in apis):
            raise ValueError("API definitions must contain named API objects")
        if path.is_dir() and (len(apis) != 1 or apis[0]["name"] != file.stem):
            raise ValueError("Each API file must contain the API matching its filename")
        definitions.extend(apis)
    names = [api["name"] for api in definitions]
    if not definitions or len(names) != len(set(names)):
        raise ValueError("API definitions must contain unique API names")
    if all(file.resolve().parent == API_DEFINITION_DIRECTORY.resolve() for file in paths):
        return apply_model_capabilities(definitions, bindings=PUBLIC_BINDINGS, include_limits=False)
    return definitions


def _definitions():
    """標準18 APIを1 API単位の正本から読み、配備順を一定に保つ。"""
    definitions = [api for path in DEFINITION_FILES for api in load_api_definitions(path)]
    if (not definitions or len(definitions) != len(STANDARD_API_NAMES)
            or {api.get("name") for api in definitions} != STANDARD_API_NAMES):
        raise ValueError("Standard API definitions must match the standard API file inventory")
    if any(path.stem != api["name"] for path, api in zip(DEFINITION_FILES, definitions)):
        raise ValueError("Standard API filenames must match their API names")
    return definitions


def standard_publication_apis(definitions: list[dict], models: list[dict]) -> list[dict]:
    """配備と維持管理資料で同じ操作の公開範囲を使う。明示指定した API はそのまま扱う。"""
    return definitions or project_foundry_apis(_definitions(), models)


def infrastructure_api_definitions(definitions: list[dict], *, foundry_models: list[dict] | None = None) -> list[dict]:
    """公開先を解決せず、基盤のWAF・監査に必要な契約だけを返す。"""
    apis = definitions or _definitions()
    if foundry_models is not None:
        apis = project_foundry_apis(apis, foundry_models)
    result = []
    for api in apis:
        constraints = {}
        for name, source in api['authorization']['operationConstraints'].items():
            constraint = {key: copy.deepcopy(source[key]) for key in ('kind', 'bodyFormat', 'parameter', 'contentTypes', 'maxRequestBytes') if key in source}
            # WAF が配備名をパスに展開する操作だけに候補を渡す。
            if source.get('kind') == 'pathModel' and 'allowedModels' in source:
                constraint['allowedModels'] = list(source['allowedModels'])
            constraints[name] = constraint
        projected = {
            'name': api.get('name', ''), 'apiType': api.get('apiType', 'http'), 'path': api['path'],
            'operations': [{key: operation[key] for key in ('name', 'method', 'urlTemplate')} for operation in api['operations']],
            'authorization': {'operationConstraints': constraints},
        }
        if 'mcp' in api:
            projected['mcp'] = {key: api['mcp'][key] for key in ('name', 'path')}
        if 'mcpProxy' in api:
            projected['mcpProxy'] = {
                'transport': api['mcpProxy']['transport'],
                'endpoints': [{key: endpoint[key] for key in ('name', 'uriTemplate')} for endpoint in api['mcpProxy']['endpoints']],
            }
        # AppGWの承認済みobserver経路の判定にだけ使い、接続・認可設定はコピーしません。
        if projected['apiType'] == 'websocket' and isinstance(api.get('websocket', {}).get('realtimeObserver'), dict):
            projected['websocket'] = {'realtimeObserver': {}}
        result.append(projected)
    return result


def resolve_publication_configuration(raw_source: dict, state: dict, *, foundry_receipt: dict | None = None) -> dict:
    """基盤の配備結果に合わせた標準API、または明示された内部APIの設定を返す。

    raw_sourceはload_configuration_sourceで読んだ派生項目を含まない設定。
    publishApisは入力値を維持し、実行可否の判定は公開コマンドが担当する。
    """
    if raw_source.get("apiDefinitions") != []:
        return normalize_configuration(raw_source)
    # 基盤の検査ではAPIを展開せず、接続先を確認してから登録用のコピーへ展開する。
    foundation = normalize_configuration(raw_source)
    bindings = _bindings(foundation, state)
    providers = foundation["credentialProviders"]
    login = foundation["gateway"]["authentication"].get("credentialLogin", {})
    if (not any(provider["name"] == "graph-delegated" for provider in providers)
            or "graph-delegated" not in login.get("providerNames", [])):
        raise ValueError("Standard APIs require the graph-delegated CM profile and shared credentialLogin setting")
    models = published_foundry_models(foundation, publication_inventory(foundation, state, foundry_receipt))
    result = copy.deepcopy(raw_source)
    result["services"]["modelDeployments"] = models
    result["apiDefinitions"] = [_bind_api(api, bindings) for api in standard_publication_apis(raw_source["apiDefinitions"], models)]
    for api in result["apiDefinitions"]:
        if api.get("credentialConnection", {}).get("mode") == "personal":
            api["credentialConnection"]["providerName"] = "graph-delegated"
        api["subscriptionKeyHeader"] = foundation["gateway"]["authentication"]["subscriptionKeyHeader"]
    return normalize_configuration(result)
