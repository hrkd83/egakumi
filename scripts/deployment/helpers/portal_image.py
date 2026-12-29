"""Portalの公開ソースを専用Linux VMでビルドし、非公開ACRへ登録する。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import lzma
from pathlib import Path
import re
import tarfile
import time

from .paths import REPOSITORY
from . import credential_image, image_build
from .image_build import read_build_receipt

MARKER = 'CORE_PORTAL_IMAGE_RESULT='
MAX_SOURCE_BYTES = 20_000_000
# Base64化後の実際のRun Command本文も別途検査し、1 MiB未満に収めます。
# https://learn.microsoft.com/azure/azure-resource-manager/management/azure-subscription-service-limits
MAX_INLINE_BYTES = 760_000
MAX_COMMAND_BYTES = 1_048_576
MAX_FILE_BYTES = 5_000_000
TOP_LEVEL_FILES = frozenset({
    'Dockerfile', '.dockerignore', 'package.json', 'package-lock.json',
    'next.config.ts', 'tsconfig.json', 'proxy.ts',
})
SOURCE_EXTENSIONS = {
    'app': {'.ts', '.tsx', '.css', '.json', '.ico', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.avif'},
    'components': {'.ts', '.tsx', '.css'},
    'lib': {'.ts', '.tsx', '.json'},
    'styles': {'.css'},
    'public': {'.ico', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.avif', '.gif', '.woff', '.woff2', '.wav'},
    'sql': {'.sql'},
}
EXTRA_FILES = frozenset({'scripts/migrate-auth.ts', 'scripts/auth-migrations.ts', 'scripts/auth-runtime-grants.ts',
                         'scripts/prepare-model-catalog.ts',
                         'scripts/prepare-realtime-worklet.ts', 'scripts/serve-portal.ts',
                         'deploy/build-image.sh', 'styles/shadcn.LICENSE.md'})
MODEL_CATALOG_PATH = 'lib/generated/model-api-definitions.json'
DOCUMENT_CONTRACT_PATH = 'lib/generated/document-analysis-contract.json'
REALTIME_WORKLET_PATH = 'public/realtime-audio-worklet.js'


def _model_catalog(root):
    """Portalが読む公開Model API定義とモデル別上限を正本から得る。"""
    folder = Path(root) / 'apps/api-gateway/apis'
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('Gateway model API definitions are missing')
    bindings_file = folder.parent / 'public-bindings.json'
    bindings = {}
    if bindings_file.exists():
        if bindings_file.is_symlink():
            raise ValueError('Gateway public model bindings must be a regular file')
        public = json.loads(bindings_file.read_text(encoding='utf-8'))
        allowed_keys = {'VOICE_LIVE_MODEL', 'VOICE_LIVE_CALLS_MODEL', 'VOICE_LIVE_API_VERSION', 'VOICE_LIVE_CALLS_API_VERSION'}
        bindings = public.get('bindings', {})
        if (public.get('schemaVersion') != 1 or set(public) != {'schemaVersion', 'bindings'} or not isinstance(bindings, dict)
                or set(bindings) != allowed_keys
                or any(not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9._-]{1,80}', value) for value in bindings.values())):
            raise ValueError('Gateway public model bindings are invalid')
    definitions = []
    for path in sorted(folder.glob('*.json')):
        if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError('Gateway model API definitions must be regular files')
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError('Gateway model API definition exceeds the size limit')
        definition = json.loads(path.read_text(encoding='utf-8'))
        # 公開モデル名とAPI版だけを解決します。接続先・認証・秘密のバインドは取り込みません。
        serialized = json.dumps(definition, ensure_ascii=False)
        for name, value in bindings.items():
            serialized = serialized.replace(json.dumps('__' + name + '__'), json.dumps(value))
        definition = json.loads(serialized)
        if str(definition.get('path', '')).startswith('models/'):
            definitions.append(definition)
    if not definitions:
        raise ValueError('Gateway model API definitions are missing')
    from catalog.model_capabilities import apply_model_capabilities, load_model_capabilities
    capabilities_file = Path(root) / 'apps/foundry/model-capabilities.json'
    if capabilities_file.parent.is_symlink() or capabilities_file.is_symlink() or not capabilities_file.is_file():
        raise ValueError('Foundry model capabilities must be a regular file')
    capabilities = load_model_capabilities(capabilities_file)
    definitions = apply_model_capabilities(definitions, capabilities)
    return definitions, {'schemaVersion': capabilities['schemaVersion'], 'entries': capabilities['entries']}


def model_catalog_snapshot(root):
    """環境に依存しない公開カタログを、再利用できる共通イメージへ同梱する。"""
    definitions, capabilities = _model_catalog(root)
    return (json.dumps({'schemaVersion': 1, 'definitions': definitions, 'modelCapabilities': capabilities}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def model_catalog_availability(deployments: list[dict], *, root=REPOSITORY) -> str:
    """Gatewayと同じ公開操作・モデルの識別子だけをPortalの実行環境へ渡す。"""
    from catalog.foundry_projection import project_foundry_apis
    definitions, _ = _model_catalog(root)
    projected = project_foundry_apis(definitions, deployments)
    available = {}
    for definition in projected:
        constraints = definition['authorization']['operationConstraints']
        websocket = definition.get('websocket', {})
        operations = {}
        for operation in definition['operations']:
            name = operation['name']
            constraint = constraints.get(name, {})
            models = [*constraint.get('allowedModels', []), *websocket.get('allowedModels', []),
                      *websocket.get('session', {}).get('models', [])]
            models.extend(value for value in (constraint.get('model'), websocket.get('queryParameters', {}).get('model')) if value)
            operations[name] = list(dict.fromkeys(model for model in models if not model.startswith('__')))
        available[definition['name']] = operations
    return json.dumps({'schemaVersion': 1, 'apis': available}, ensure_ascii=True, separators=(',', ':'))


def document_contract_snapshot(root):
    """公開Document契約から対応版だけを同梱し、古いローカル生成物を使わない。"""
    from .apim_document_contract import load_document_api_version
    schema = Path(root) / 'apps/api-gateway/schemas/document-analysis.json'
    if schema.is_symlink() or not schema.is_file():
        raise ValueError('The public Document contract must be a regular file')
    return (json.dumps({'apiVersion': load_document_api_version(root)}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def allowed_source_path(name):
    """Dockerへ渡してよいアプリ資材だけを選び、ローカル秘密情報を除外する。"""
    path = Path(name)
    parts = path.parts
    if path.is_absolute() or '..' in parts or not parts or '\\' in name or ':' in name:
        return False
    if any(part in ('node_modules', '.next', '.git', 'tests', 'secrets') or part.startswith('.env')
           for part in parts):
        return False
    if name in TOP_LEVEL_FILES or name in EXTRA_FILES:
        return True
    return len(parts) > 1 and path.suffix.lower() in SOURCE_EXTENSIONS.get(parts[0], set())


def source_bundle(root=REPOSITORY):
    """公開資材を再現可能なtarへまとめる。node_modulesや.envは参照しない。"""
    source = Path(root) / 'apps/portal'
    if source.parent.is_symlink() or source.is_symlink():
        raise ValueError('Portal source directories must not be symbolic links')
    files = [source / name for name in TOP_LEVEL_FILES]
    for directory in SOURCE_EXTENSIONS:
        folder = source / directory
        if folder.is_symlink():
            raise ValueError('Portal source directories must not be symbolic links')
        if folder.is_dir():
            for path in folder.rglob('*'):
                if path.is_symlink():
                    raise ValueError('Portal source files must not be symbolic links')
                if (path.is_file() and path.relative_to(source).as_posix() not in {MODEL_CATALOG_PATH, DOCUMENT_CONTRACT_PATH, REALTIME_WORKLET_PATH}
                        and allowed_source_path(path.relative_to(source).as_posix())):
                    files.append(path)
    files.extend(source / name for name in EXTRA_FILES if (source / name).exists())
    paths = {path.relative_to(source).as_posix(): (path, source) for path in files}
    if len(paths) > 1000:
        raise ValueError('Portal source contains too many files for the inline build')
    if not (source / 'app').is_dir() or not (source / 'sql/001_initial.sql').is_file():
        raise ValueError('Portal application or SQL sources are missing')
    total = 0
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as archive:
        for name, (path, allowed_root) in sorted(paths.items()):
            if (path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != source.parent)
                    or not path.is_file() or not path.resolve().is_relative_to(allowed_root.resolve())):
                raise ValueError('Portal build source must be a regular file')
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError('Portal build source file exceeds the size limit')
            data = path.read_bytes()
            if path.suffix in {'.mjs', '.ts', '.tsx', '.css', '.json', '.md', '.sh', '.sql', '.svg'} or path.name in {'Dockerfile', '.dockerignore'}:
                data = data.decode('utf-8').replace('\r\n', '\n').encode('utf-8')
            total += len(data)
            if total > MAX_SOURCE_BYTES:
                raise ValueError('Portal build source exceeds the size limit')
            item = tarfile.TarInfo(name)
            item.size, item.mode, item.mtime = len(data), 0o600, 0
            archive.addfile(item, io.BytesIO(data))
        for name, snapshot in ((MODEL_CATALOG_PATH, model_catalog_snapshot(root)),
                               (DOCUMENT_CONTRACT_PATH, document_contract_snapshot(root))):
            total += len(snapshot)
            if total > MAX_SOURCE_BYTES:
                raise ValueError('Portal source exceeds the size limit')
            item = tarfile.TarInfo(name)
            item.size, item.mode, item.mtime = len(snapshot), 0o600, 0
            archive.addfile(item, io.BytesIO(snapshot))
    # XZは時刻やOS名をヘッダーへ含めず、標準ライブラリだけで展開できる。
    # 方式・圧縮率・検査方式を固定し、WindowsとWSLで同じ資材を照合する。
    data = lzma.compress(raw.getvalue(), format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=9)
    if len(data) > MAX_INLINE_BYTES:
        raise ValueError('Portal source exceeds the inline build limit; use a scoped source artifact instead')
    return data, hashlib.sha256(data).hexdigest()


def build_targets(config, state):
    return image_build.build_targets(config, state, output='portal', repository='portal')


def render_build_script(config, targets, data, source_hash, build_tag, root=REPOSITORY):
    if (not re.fullmatch(r'[a-z0-9]+\.azurecr\.io', targets['registryServer'])
            or not re.fullmatch(r'[0-9a-fA-F-]{36}', config['tenantId'])
            or not re.fullmatch(r'[0-9a-f]{64}', source_hash)
            or not re.fullmatch(r'build-[0-9a-f]{32}', build_tag)
            or len(data) > MAX_INLINE_BYTES or hashlib.sha256(data).hexdigest() != source_hash):
        raise ValueError('Invalid portal image build inputs')
    script = (Path(root) / 'apps/portal/deploy/build-image.sh').read_text(encoding='utf-8').replace('\r\n', '\n')
    for key, value in {'__REGISTRY__': targets['registryServer'],
                       '__SOURCE_BASE64__': base64.b64encode(data).decode(), '__SOURCE_SHA256__': source_hash,
                       '__BUILD_TAG__': build_tag}.items():
        script = script.replace(key, value)
    return script


def reusable_image(config, state, source_hash, path, *, transport=None):
    """実行時に現在のACR世代まで確認できた成功イメージだけを再利用する。"""
    receipt = read_build_receipt(path)
    # 既定の計画はネットワーク0。旧形式の世代なしreceiptも成功へ読み替えない。
    if transport is None or not receipt or not isinstance(receipt.get('registryGeneration'), dict):
        return None
    targets = build_targets(config, state)
    generation = image_build.current_registry_generation(transport, targets)
    return image_build.reusable_digest(receipt, source_hash, targets['repository'], registry_generation=generation)


def build_command_body(location, script, *, tags=None):
    """ソースを含む要求全体を測り、Base64・JSONエスケープ後の本文上限を守る。"""
    body = {'location': location, 'properties': {
        'source': {'script': script}, 'asyncExecution': True, 'timeoutInSeconds': 2400,
        'treatFailureAsDeploymentFailure': True,
    }}
    if tags is not None:
        body['tags'] = tags
    if len(json.dumps(body).encode('utf-8')) >= MAX_COMMAND_BYTES:
        raise ValueError('Portal image Run Command exceeds the request size limit')
    return body


def parse_build_result(view, source_hash):
    return image_build.parse_build_result(view, source_hash, marker=MARKER, label='Portal')


def build_image(config, state, transport, *, data, source_hash, record, sleep=time.sleep,
                monotonic=time.monotonic, progress=print, timeout=2700, prior_receipt=None):
    if len(data) > MAX_INLINE_BYTES or hashlib.sha256(data).hexdigest() != source_hash:
        raise ValueError('Portal source archive checksum or size is invalid')
    return credential_image.build_image(
        config, state, transport, data=data, source_hash=source_hash, record=record, sleep=sleep,
        monotonic=monotonic, progress=progress, timeout=timeout, prior_receipt=prior_receipt,
        pipeline=(build_targets, render_build_script, parse_build_result, image_build.ensure_private_registry, 'ポータル', MARKER),
        command_body=build_command_body)
