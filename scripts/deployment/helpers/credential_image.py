"""公開ソースから専用Linux VMで非公開ACR用イメージを作る。"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
from pathlib import Path
import re
import tarfile
import time

from .paths import REPOSITORY
from . import build_worker, image_build
from .image_build import read_build_receipt

COMPUTE_API = '2024-07-01'
REGISTRY_API = '2025-11-01'
MARKER = 'CORE_CREDENTIAL_IMAGE_RESULT='


def source_bundle(root=REPOSITORY):
    """実行に必要な公開資材だけを梱包。params/secrets/ローカル状態は含めない。"""
    source = Path(root) / 'apps' / 'credential-broker'
    folders = ('credential_broker', 'sql')
    if source.is_symlink() or any((source / name).is_symlink() for name in folders):
        raise ValueError('Image source directories must not be symbolic links')
    files = [source / name for name in ('Dockerfile', 'requirements.txt')]
    files += sorted((source / 'credential_broker').glob('*.py'))
    files += sorted((source / 'sql').glob('*.sql'))
    if not any(path.name == 'app.py' for path in files) or not any(path.suffix == '.sql' for path in files):
        raise ValueError('Application image build sources are missing')
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as archive:
        for path in files:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(source.resolve()):
                raise ValueError('Application image source must be a regular file')
            data = path.read_text(encoding='utf-8').replace('\r\n', '\n').encode()
            item = tarfile.TarInfo(path.relative_to(source).as_posix())
            item.size, item.mode, item.mtime = len(data), 0o600, 0
            archive.addfile(item, io.BytesIO(data))
    data = gzip.compress(raw.getvalue(), mtime=0)
    if len(data) > 400_000:
        raise ValueError('Application image source exceeds the inline build limit')
    return data, hashlib.sha256(data).hexdigest()


def build_targets(config, state):
    return image_build.build_targets(config, state, output='credentialBroker', repository='credential-broker')


def render_build_script(config, targets, data, source_hash, build_tag, root=REPOSITORY):
    if (not re.fullmatch(r'[a-z0-9]+\.azurecr\.io', targets['registryServer'])
            or not re.fullmatch(r'[0-9a-fA-F-]{36}', config['tenantId'])
            or not re.fullmatch(r'[0-9a-f]{64}', source_hash)
            or not re.fullmatch(r'build-[0-9a-f]{32}', build_tag)):
        raise ValueError('Invalid credential image build inputs')
    script = (Path(root) / 'apps/credential-broker/deploy/build-image.sh').read_text(encoding='utf-8').replace('\r\n', '\n')
    startup_check = ('import os; from pathlib import Path; import credential_broker.cli; import credential_broker.app; '
                     'assert os.getuid() == 10001; assert "CREATE TABLE broker.Pools" in Path("/app/sql/001_initial.sql").read_text()')
    for key, value in {'__REGISTRY__': targets['registryServer'],
                       '__SOURCE_BASE64__': base64.b64encode(data).decode(), '__SOURCE_SHA256__': source_hash,
                       '__BUILD_TAG__': build_tag, '__STARTUP_CHECK__': startup_check,
                       '__SOURCE_SUBDIRECTORIES__': repr(('credential_broker', 'sql')),
                       '__IMAGE_REPOSITORY__': 'credential-broker', '__RESULT_MARKER__': MARKER}.items():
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


def checked(transport, method, path, body=None, *, allowed=(200, 201, 202, 204), label):
    return checked_response(transport.request(method, path, body), allowed=allowed, label=label)


def checked_response(response, *, allowed=(200, 201, 202, 204), label):
    """既に受けたARM応答を検証し、変更要求を再送しない。"""
    if response.get('statusCode') not in allowed:
        def codes(error, depth=0):
            if not isinstance(error, dict) or depth > 4:
                return []
            code = error.get('code', '')
            result = [code] if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', code) else []
            details = error.get('details')
            for child in details[:5] if isinstance(details, list) else []:
                result.extend(codes(child, depth + 1))
            return result
        error = response.get('body')
        error = error.get('error') if isinstance(error, dict) else None
        chain = list(dict.fromkeys(codes(error)))[:10]
        code = ': ' + ' > '.join(chain) if chain else ''
        raise ValueError(f'{label} failed (HTTP {response.get("statusCode", 0)}{code})')
    # ARM returns a nonempty {error: ...} document for an absent resource.
    # An explicitly allowed 404 is absence, never an existing pending operation.
    if response.get('statusCode') == 404:
        return {}
    return response.get('body') or {}


def parse_build_result(view, source_hash):
    return image_build.parse_build_result(view, source_hash, marker=MARKER, label='Credential')


def _run_image_command(transport, command_id, requested, receipt, record, *, deadline, sleep, monotonic, progress):
    path = command_id + '?api-version=' + COMPUTE_API
    started = transport.request('PUT', path, requested)
    observed = image_build.reconcile_start_503(transport, path, requested, started, receipt, record)
    if observed is None:
        checked_response(started, label='Start the temporary Linux image command')
    notice = monotonic() + 60
    while monotonic() < deadline:
        result = observed if observed is not None else checked(
            transport, 'GET', path + '&$expand=instanceView', allowed=(200, 404), label='Read temporary Linux image command')
        observed = None
        properties = result.get('properties') or {}
        if result and (str(result.get('id', '')).casefold() != command_id.casefold()
                       or properties.get('source') != requested['properties']['source']):
            raise ValueError('Image command status does not match the requested worker and script')
        view = properties.get('instanceView') or {}
        execution_state = view.get('executionState')
        provisioning_state = properties.get('provisioningState')
        if execution_state == 'Succeeded':
            if provisioning_state == 'Succeeded':
                return view
            if provisioning_state not in ('Creating', 'Updating'):
                raise ValueError('Image Run Command provisioning did not reach Succeeded')
            # ゲストの完了が先に見えた場合は、同じ命令の ARM 状態が確定するまで読み戻します。
        elif execution_state in build_worker.TERMINAL:
            return view
        elif provisioning_state == 'Failed':
            raise ValueError('Image Run Command provisioning failed')
        if monotonic() >= notice:
            progress('専用Linux VMでのイメージ処理を継続中です。', flush=True)
            notice = monotonic() + 60
        sleep(10)
    raise ValueError('Image build exceeded the wait limit')


def build_image(config, state, transport, *, data, source_hash, record, sleep=time.sleep,
                monotonic=time.monotonic, progress=print, timeout=2700, prior_receipt=None,
                pipeline=None, registry_api=REGISTRY_API, command_body=None, repository=REPOSITORY):
    """専用Linux VMで、1リポジトリのイメージを構築し一時資源を回収する。"""
    pipeline = pipeline or (build_targets, render_build_script, parse_build_result,
                            image_build.ensure_private_registry, '認証窓口', MARKER)
    select_targets, render_script, parse_result, validate_registry, component, marker = pipeline
    targets = select_targets(config, state)
    prior = dict(prior_receipt or {})
    if prior.get('workerPurpose') == targets['repository'] and prior.get('temporaryResourcesRemoved') is not True:
        build_worker.recover_receipt(config, transport, prior, sleep=sleep)
        prior['temporaryResourcesRemoved'] = True
        record(prior)
    registry = checked(transport, 'GET', targets['registryId'] + '?api-version=' + registry_api, label='Read private registry')
    validate_registry(registry)
    generation = image_build.registry_generation(registry, targets)
    reused = image_build.reusable_digest(prior, source_hash, targets['repository'], registry_generation=generation)
    if reused:
        return reused
    receipt = {'status': 'building', 'sourceSha256': source_hash, 'imageDigest': None, 'registryGeneration': generation}

    def save(details):
        receipt.update(details)
        record(receipt)

    try:
        with build_worker.worker_session(config, transport, targets['repository'], save=save, sleep=sleep) as worker:
            build_tag = 'build-' + worker.attempt
            script = render_script(config, targets, data, source_hash, build_tag)
            body = (command_body(config['location'], script, tags=worker.tags) if command_body else
                    {'location': config['location'], 'tags': worker.tags, 'properties': {
                        'source': {'script': script}, 'asyncExecution': True, 'timeoutInSeconds': 2400,
                        'treatFailureAsDeploymentFailure': True,
                    }})
            wait = {'deadline': monotonic() + timeout, 'sleep': sleep, 'monotonic': monotonic, 'progress': progress}
            progress(f'{component}: 専用Linux VMでイメージを作成し、自己検査を実行します。', flush=True)
            view = _run_image_command(transport, worker.command_id, body, receipt, record, **wait)
            image_id = image_build.parse_local_build_result(view, source_hash, marker=marker, label=component)
            script = image_build.render_private_push_script(
                repository, config, targets, source_hash, build_tag, image_id, marker=marker, identity_id=worker.identity_id)
            push = {'location': config['location'], 'tags': worker.tags, 'properties': {
                'source': {'script': script}, 'asyncExecution': True, 'timeoutInSeconds': 720,
                'treatFailureAsDeploymentFailure': True,
            }}
            if monotonic() >= wait['deadline']:
                raise ValueError('Image build exceeded the wait limit')
            build_worker.grant_push_role(worker, transport, sleep=sleep)
            progress(f'{component}: 検査済みイメージを非公開ACRへ登録します。', flush=True)
            view = _run_image_command(transport, worker.vm_id + '/runCommands/push', push, receipt, record, **wait)
            save({'status': 'built', 'imageDigest': parse_result(view, source_hash)})
    except BaseException:
        if receipt['status'] != 'built':
            save({'status': 'failed'})
        raise
    return receipt['imageDigest']
