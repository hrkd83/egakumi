"""Portalと資格情報窓口に共通する、イメージ構築前後の照合。"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import tarfile

from .build_worker import IMDS_ORIGIN
from .registry_naming import registry_name


def source_bundle(sources, *, root=None):
    """公開ビルド入力として指定した通常ファイルだけを梱包する。"""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for path in sources:
            if path.resolve() != path or not path.is_file() or path.stat().st_size > 400_000:
                raise ValueError("Image source is not an approved regular file")
            data = path.read_bytes().replace(b"\r\n", b"\n")
            name = path.name if root is None else path.relative_to(root).as_posix()
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.mtime = len(data), 0o600, 0
            archive.addfile(entry, io.BytesIO(data))
    data = gzip.compress(raw.getvalue(), mtime=0)
    if len(data) > 400_000:
        raise ValueError("Image source archive exceeds the inline build limit")
    return data, hashlib.sha256(data).hexdigest()


def render_private_build_script(root, config, target, data, source_hash, build_tag, *,
                                repository, marker, names, startup_check):
    if (not re.fullmatch(r"[a-z0-9]+\.azurecr\.io", target["registryServer"])
            or not re.fullmatch(r"[0-9a-fA-F-]{36}", config["tenantId"])
            or not re.fullmatch(r"[0-9a-f]{64}", source_hash)
            or not re.fullmatch(r"build-[0-9a-f]{32}", build_tag)
            or not re.fullmatch(r"[a-z0-9-]+", repository)
            or not re.fullmatch(r"[A-Z_]+=", marker)
            or any(not (re.fullmatch(r"[A-Za-z0-9_.-]+", name) and name not in (".", "..")
                        or repository == "pii-relay" and re.fullmatch(r"pii_relay/[a-z_]+\.py", name))
                   for name in names)):
        raise ValueError("Invalid private image build inputs")
    path = Path(root).resolve() / "infra/guest/build-private-image.sh"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("Image build script is not an approved regular file")
    script = path.read_text(encoding="utf-8")
    values = {
        "__REGISTRY__": target["registryServer"],
        "__SOURCE_BASE64__": base64.b64encode(data).decode(), "__SOURCE_SHA256__": source_hash,
        "__BUILD_TAG__": build_tag, "__IMAGE_REPOSITORY__": repository,
        "__RESULT_MARKER__": marker, "__REQUIRED_SOURCE_NAMES__": repr(tuple(sorted(names))),
        "__STARTUP_CHECK__": startup_check,
    }
    for key, value in values.items():
        if key not in script:
            raise ValueError("Image build script is missing a protected template marker")
        script = script.replace(key, value)
    return script


def render_private_push_script(root, config, target, source_hash, build_tag, image_id, *, marker, identity_id):
    values = {
        "__REGISTRY__": (target["registryServer"], r"[a-z0-9]+\.azurecr\.io"),
        "__TENANT__": (config["tenantId"], r"[0-9a-fA-F-]{36}"),
        "__SOURCE_SHA256__": (source_hash, r"[0-9a-f]{64}"),
        "__BUILD_TAG__": (build_tag, r"build-[0-9a-f]{32}"),
        "__IMAGE_REPOSITORY__": (target["repository"], r"[a-z0-9-]+"),
        "__RESULT_MARKER__": (marker, r"[A-Z_]+="),
        "__LOCAL_IMAGE_ID__": (image_id, r"sha256:[0-9a-f]{64}"),
        "__WORKER_IDENTITY__": (identity_id, r"/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[a-zA-Z0-9._()-]+"
                                            r"/providers/Microsoft\.ManagedIdentity/userAssignedIdentities/[a-z0-9-]+"),
    }
    if any(not re.fullmatch(pattern, value) for value, pattern in values.values()):
        raise ValueError("Invalid private image push inputs")
    path = Path(root).resolve() / "infra/guest/push-private-image.sh"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("Image push script is not an approved regular file")
    script = path.read_text(encoding="utf-8").replace("__IMDS_ORIGIN__", IMDS_ORIGIN)
    for key, (value, _) in values.items():
        if key not in script:
            raise ValueError("Image push script is missing a protected template marker")
        script = script.replace(key, value)
    return script


def build_targets(config, state, *, output, repository):
    """配備記録を照合し、専用ワーカーが書き込むACRとリポジトリを返す。"""
    base = '/subscriptions/' + config['subscriptionId']
    groups, stem = config['resourceGroupNames'], config['resourceStem']
    registry = registry_name(stem)
    if state['outputs'][output]['registryName'] != registry:
        raise ValueError('Infrastructure outputs do not identify the configured build registry')
    return {'registryId': base + '/resourceGroups/' + groups['svc'] + '/providers/Microsoft.ContainerRegistry/registries/' + registry,
            'registryServer': registry + '.azurecr.io',
            'repository': repository}


def read_build_receipt(path):
    try:
        receipt = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return receipt if isinstance(receipt, dict) else {}


def ensure_private_registry(registry):
    """ビルドと ACA pull に必要な非公開ACRの設定を照合する。"""
    properties = registry.get('properties') or {}
    policy = (properties.get('policies') or {}).get('azureADAuthenticationAsArmPolicy') or {}
    if (registry.get('sku', {}).get('name') != 'Premium'
            or properties.get('publicNetworkAccess') != 'Disabled'
            or properties.get('networkRuleBypassOptions') != 'None'
            or properties.get('adminUserEnabled') is not False or properties.get('anonymousPullEnabled') is not False
            or properties.get('dataEndpointEnabled') is not True
            or str(properties.get('roleAssignmentMode', '')).casefold() != 'abacrepositorypermissions'
            or str(policy.get('status', '')).casefold() != 'enabled'):
        raise ValueError('The private registry requires the configured data endpoints, repository permissions and ARM audience')


def registry_generation(registry, targets):
    """ARMが返すACRの作成日時で、同名の再作成を識別する。"""
    properties = registry.get('properties', {}) if isinstance(registry, dict) else {}
    if (not isinstance(registry, dict) or not isinstance(properties, dict)
            or str(registry.get('id', '')).casefold() != targets['registryId'].casefold()
            or properties.get('loginServer') != targets['registryServer']):
        raise ValueError('Build registry differs from the configured registry')
    value = properties.get('creationDate')
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})', value) if isinstance(value, str) else None
    if match is None:
        raise ValueError('Registry creation generation could not be verified')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError('Registry creation generation could not be verified') from None
    # Azureの100ns桁を落とさず、UTC表記と末尾ゼロだけを正規化する。
    fraction = (match.group(2) or '').rstrip('0')
    created = parsed.strftime('%Y-%m-%dT%H:%M:%S') + ('.' + fraction if fraction else '') + 'Z'
    return {'resourceId': targets['registryId'].casefold(), 'createdAt': created}


def current_registry_generation(transport, targets):
    """再利用直前に対象ACRだけを読み、403や不明状態をキャッシュmissにしない。"""
    response = transport.request('GET', targets['registryId'] + '?api-version=2025-11-01')
    if not isinstance(response, dict):
        raise ValueError('Registry generation read could not be verified')
    if response.get('statusCode') == 404:
        return None
    if response.get('statusCode') != 200:
        raise ValueError('Registry generation read could not be verified')
    ensure_private_registry(response.get('body'))
    return registry_generation(response.get('body'), targets)


def reusable_digest(receipt, source_hash, repository, *, registry_generation):
    """同じソースを構築し、一時権限の回収まで完了した記録だけを認める。"""
    if (not isinstance(registry_generation, dict) or receipt.get('registryGeneration') != registry_generation
            or receipt.get('status') != 'built' or receipt.get('sourceSha256') != source_hash
            or receipt.get('workerPurpose') != repository
            or receipt.get('temporaryResourcesRemoved') is not True
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', str(receipt.get('imageDigest', '')))):
        return None
    return receipt['imageDigest']


def _read_stage_result(view, *, marker, label):
    values = []
    for line in view.get('output', '').splitlines():
        if line.startswith(marker):
            try:
                values.append(json.loads(line[len(marker):]))
            except ValueError:
                pass
    value = values[-1] if values and isinstance(values[-1], dict) else {}
    if (view.get('executionState') != 'Succeeded' or type(view.get('exitCode')) is not int
            or view['exitCode'] != 0):
        stage = value.get('stage', 'managed-run-command')
        if not isinstance(stage, str) or not re.fullmatch(r'[a-z-]+', stage):
            stage = 'managed-run-command'
        raise ValueError(label + ' image build failed at ' + stage)
    return value


def parse_local_build_result(view, source_hash, *, marker, label):
    value = _read_stage_result(view, marker=marker, label=label)
    image_id = value.get('imageId', '')
    if (value.get('status') != 'local-image' or value.get('sourceSha256') != source_hash
            or not isinstance(image_id, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id)):
        raise ValueError(label + ' image build did not return a verified local image ID')
    return image_id


def parse_build_result(view, source_hash, *, marker, label):
    value = _read_stage_result(view, marker=marker, label=label)
    if (value.get('status') != 'built' or value.get('sourceSha256') != source_hash
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', str(value.get('imageDigest', '')))):
        raise ValueError(label + ' image build did not return a verified digest')
    return value['imageDigest']


def reconcile_start_503(transport, path, requested, response, receipt, record):
    """Startの503だけを同じ命令のGET一回で照合する。PUTや新命令は追加しない。"""
    if response.get('statusCode') != 503:
        return None
    receipt.update(startHttpStatus=503, startAcceptance='unconfirmed', start503Readback='unconfirmed')
    record(receipt)
    try:
        observed = transport.request('GET', path + '&$expand=instanceView')
    except Exception:
        return None  # 元503を呼出元が失敗にし、通常のfinallyで回収する。
    if not isinstance(observed, dict):
        return None
    status = observed.get('statusCode')
    receipt['startReadbackHttpStatus'] = status if type(status) is int and 100 <= status <= 599 else None
    receipt['start503Readback'] = 'mismatch' if status == 200 else 'not-confirmed'
    body = observed.get('body')
    properties = body.get('properties') if isinstance(body, dict) else None
    expected = requested['properties']
    same = lambda a, b: isinstance(a, str) and isinstance(b, str) and a.casefold() == b.casefold()
    matched = (type(status) is int and status == 200 and isinstance(body, dict) and isinstance(properties, dict)
        and same(body.get('id'), path.split('?', 1)[0])
        and same(body.get('type'), 'Microsoft.Compute/virtualMachines/runCommands')
        and body.get('name') == path.split('?', 1)[0].rsplit('/', 1)[1]
        and same(body.get('location'), requested['location'])
        and properties.get('source') == expected['source']
        and properties.get('asyncExecution') is expected['asyncExecution']
        and type(properties.get('timeoutInSeconds')) is int
        and properties['timeoutInSeconds'] == expected['timeoutInSeconds']
        and properties.get('treatFailureAsDeploymentFailure') is expected['treatFailureAsDeploymentFailure'])
    if matched:
        # Azureが返す既知の空の既定値だけを許す。実行主体・引数・出力先を追加しない。
        empty_lists = {'parameters', 'protectedParameters'}
        empty_text = {'runAsUser', 'runAsPassword', 'outputBlobUri', 'errorBlobUri'}
        known = set(expected) | {'provisioningState', 'instanceView'} | empty_lists | empty_text
        view = properties.get('instanceView', {})
        matched = (set(properties) <= known
            and all(properties.get(key) in (None, []) for key in empty_lists)
            and all(properties.get(key) in (None, '') for key in empty_text)
            and properties.get('provisioningState') in ('Creating', 'Updating', 'Succeeded', 'Failed')
            and isinstance(view, dict)
            and view.get('executionState') in ('Unknown', 'Pending', 'Running', 'Succeeded', 'Failed', 'TimedOut', 'Canceled'))
    if matched:
        receipt.update(startAcceptance='existing-command-matched', start503Readback='matched-existing-command')
    record(receipt)
    return body if matched else None
