#!/usr/bin/env python3
"""稼働確認済みの Broker で cm.py だけを変更したイメージを反映する。"""
from __future__ import annotations

import os
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['AZURE_LOGGING_ENABLE_LOG_FILE'] = 'false'

import argparse
import copy
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.deploy_gateway import build_state, foundation_inputs, group_scope
from deployment.helpers import credential_image, image_build
from deployment.helpers.broker_workload import verify_workload
from deployment.helpers.credential_pools import resource_names
from deployment.helpers.private_permissions import check_private_permissions
from deployment.lifecycle import ArmTransport, azure_preflight
from operations.common import OperationContext, OperationError
from broker_deployment import APP_API, prepare_broker_only_update, wait_for_application


def require(condition):
    if not condition:
        raise OperationError('Broker image update precondition did not match')


def _images(ctx, previous_build, previous_commit, target_commit):
    w = ctx.workspace
    path = w.checked(previous_build)
    require(path.parent == w.state / 'operations' and path.name.endswith('-broker-previous-build.json'))
    current = w.checked(w.state / 'credential-broker-build.json')
    for directory in (w.root.parent, w.root, w.state, path.parent):
        check_private_permissions(directory, directory=True)
    for file in (path, current):
        check_private_permissions(file)
    prior = json.loads(path.read_text(encoding='utf-8'))
    require(prior['kind'] == 'broker-previous-build')
    old_source, new_source = credential_image.cm_update_sources(previous_commit, target_commit)
    state = build_state(ctx.state, foundation_inputs(ctx.config, ctx.state))
    targets = credential_image.build_targets(ctx.config, state)
    generation = image_build.current_registry_generation(ctx.transport, targets)
    digests = [image_build.reusable_digest(receipt, source, targets['repository'],
                                            registry_generation=generation)
               for receipt, source in ((prior['build'], old_source),
                                       (image_build.read_build_receipt(current), new_source))]
    require(all(digests) and digests[0] != digests[1])
    prefix = targets['registryServer'] + '/credential-broker@'
    return prefix + digests[0], prefix + digests[1], prior['applicationRevision'], new_source


def _targets(config):
    base = group_scope(config) + '/providers/Microsoft.App/'
    names = resource_names(config)
    return {key: base + kind + names[key] for key, kind in (
        ('schemaJob', 'jobs/'), ('reconcileJob', 'jobs/'), ('application', 'containerApps/'))}


def _executions(ctx, job):
    """同じジョブの継続ページだけをたどり、不完全な一覧では停止する。"""
    path = job + '/executions'
    response = ctx.request('GET', path, APP_API)
    seen = set()
    while True:
        require(response['statusCode'] == 200)
        body = response['body']
        yield from body['value']
        link = body.get('nextLink')
        if not link:
            return
        url = urlsplit(link)
        require(url.scheme == 'https' and url.netloc == 'management.azure.com' and not url.fragment
                and url.path.casefold() == path.casefold()
                and parse_qs(url.query).get('api-version') == [APP_API]
                and link not in seen and len(seen) < 50)
        seen.add(link)
        response = ctx.transport.request('GET', link)


def _jobs_idle(ctx, ids, previous_image):
    for role in ('schemaJob', 'reconcileJob'):
        rows = list(_executions(ctx, ids[role]))
        require(rows and all(row['properties']['status'] in ('Succeeded', 'Failed', 'Stopped')
                             for row in rows))
        if role == 'schemaJob':
            # 初期化の証跡が失われた場合や、別の移行が失敗した後には適用しない。
            latest = max(rows, key=lambda row: row['properties']['startTime'])
            data = latest['properties']
            container, = data['template']['containers']
            require(latest['id'].casefold().startswith(ids[role].casefold() + '/executions/')
                    and data['status'] == 'Succeeded' and data['endTime']
                    and container['name'] == 'schema' and container['image'] == previous_image
                    and container['args'] == ['migrate'])


def _container(resource):
    container, = resource['properties']['template']['containers']
    return container


def _fingerprint(resource):
    """コンテナと配備設定を比較し、実行時の状態・新旧のイメージは別に検査する。"""
    properties = resource['properties']
    template = copy.deepcopy(properties['template'])
    del template['containers'][0]['image']
    data = [resource['id'].casefold(), resource['identity'], resource.get('tags'), template,
            properties['configuration'], properties.get('environmentId'), properties.get('managedEnvironmentId'),
            properties['workloadProfileName']]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _read(ctx, role, resource_id):
    kind = 'containerApps' if role == 'application' else 'jobs'
    return ctx.verify_resource(resource_id, APP_API, 'Microsoft.App/' + kind)


def _change(ctx, role, resource_id, before, after, expected, *, timeout=900):
    # 配列は ARM の PATCH で置換される。直前に再取得した単一コンテナの設定を保持する。
    current = _read(ctx, role, resource_id)
    require(current['properties']['provisioningState'] == 'Succeeded'
            and _fingerprint(current) == expected and _container(current)['image'] == before)
    container = copy.deepcopy(_container(current))
    container['image'] = after
    body = {'properties': {'template': {'containers': [container]}}}
    result = ctx.request('PATCH', resource_id, APP_API, body)
    require(result['statusCode'] in (200, 201, 202))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        updated = _read(ctx, role, resource_id)
        props = updated['properties']
        require(props['provisioningState'] not in ('Failed', 'Canceled'))
        if props['provisioningState'] == 'Succeeded' and _container(updated)['image'] == after:
            require(_fingerprint(updated) == expected)
            if role == 'application':
                require(props['latestRevisionName'] != current['properties']['latestRevisionName'])
                wait_for_application(ctx.config, ctx.transport, timeout=max(1, deadline - time.monotonic()))
            return
        time.sleep(10)
    raise OperationError('Image update is still pending')


def _resources(plan, ids):
    return {key: plan['snapshot'][rid + '?api-version=' + APP_API]['body']
            for key, rid in ids.items()}


def update(ctx, args, progress=print):
    """呼出側で対象環境の排他を保持する。計画時の Azure 操作は GET のみ。"""
    progress('source-and-build')
    evidence = _images(ctx, args.previous_build, args.previous_commit, args.target_commit)
    before, after, revision, source = evidence
    progress('current-workload')
    ids = _targets(ctx.config)
    plan = prepare_broker_only_update(ctx.config, ctx.state, ctx.transport, config_path=ctx.config_path)
    require(plan['sourceSha256'] == source)
    resources = _resources(plan, ids)
    settings = {k: _fingerprint(r) for k, r in resources.items()}
    images = {k: _container(r)['image'] for k, r in resources.items()}
    require(not resources['application']['properties']['template'].get('revisionSuffix'))
    checkpoint = {'version': 1, 'previousImage': before, 'targetImage': after,
                  'revision': revision, 'previousCommit': args.previous_commit,
                  'targetCommit': args.target_commit, 'settings': settings}
    path = ctx.workspace.checked(ctx.workspace.state / 'operations' / ('broker-cm-' + source + '.json'))
    if args.resume:
        check_private_permissions(path)
        require(json.loads(path.read_text(encoding='utf-8')) == checkpoint)
        # Job 2件、App の順で確定した範囲だけを再開する。
        require(list(images.values()) in [[after] * n + [before] * (3 - n) for n in range(4)])
    else:
        require(all(image == before for image in images.values()) and not path.exists())
    if images['application'] == before:
        require(verify_workload(ctx.config, plan, before, job_images=images) == revision)
    else:
        verify_workload(ctx.config, plan, after, previous_revision=revision)
    progress('schema-history')
    _jobs_idle(ctx, ids, before)
    for key, rid in ids.items():
        actual = _read(ctx, key, rid)
        require(_fingerprint(actual) == settings[key] and _container(actual)['image'] == images[key])
    if not args.execute:
        return 'planned'
    require(_images(ctx, args.previous_build, args.previous_commit, args.target_commit) == evidence)
    if not args.resume:
        check_private_permissions(ctx.save_private(path, checkpoint))
    for role, rid in ids.items():
        if images[role] == after:
            continue
        progress(role)
        _jobs_idle(ctx, ids, before)
        ctx.record('broker-cm-update', {'stage': role, 'status': 'starting', 'sourceSha256': source})
        _change(ctx, role, rid, before, after, settings[role])
        ctx.record('broker-cm-update', {'stage': role, 'status': 'updated', 'sourceSha256': source})
    progress('verify-release')
    deployed = prepare_broker_only_update(ctx.config, ctx.state, ctx.transport, config_path=ctx.config_path)
    require(deployed['sourceSha256'] == source)
    ready = verify_workload(ctx.config, deployed, after, previous_revision=revision)
    require(settings == {k: _fingerprint(r) for k, r in _resources(deployed, ids).items()})
    ctx.record('broker-cm-update', {'status': 'ready', 'image': after, 'revision': ready,
                                    'sourceSha256': source, 'schemaJobStarted': False})
    return 'ready'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--previous-build', type=Path, required=True)
    parser.add_argument('--previous-commit', required=True)
    parser.add_argument('--target-commit', required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    stage = 'preflight'

    def report(label):
        nonlocal stage
        stage = label
        print('Broker CM update - ' + label, flush=True)

    try:
        ctx = OperationContext.load(args.config)
        with ctx.locked():
            azure_preflight(ctx.config)
            ctx.transport = ArmTransport(ctx.config)
            status = update(ctx, args, report)
        print('Broker CM update - ' + status, flush=True)
        return 0
    except Exception:
        # 例外本文には Azure の識別子やローカルのパスが入り得る。
        print('Broker CM update stopped at ' + stage, file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
