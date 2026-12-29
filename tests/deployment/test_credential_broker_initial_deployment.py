"""Brokerイメージの梱包・ビルド失敗・一時権限回収と起動判定を確認する。"""
import copy
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from uuid import UUID
from tests import REPOSITORY

ROOT = REPOSITORY
sys.path.insert(0, str(ROOT / 'apps/credential-broker/deploy'))
import broker_deployment as deploy
from deployment.helpers import credential_image as image
from deployment.helpers import build_worker, cleanup
from tests.support.build_worker_fixtures import BuildArm
from deployment.helpers.apim_naming import apim_name
from tests.identity.test_credential_pool_deployment import configured

DIGEST = 'sha256:' + 'a' * 64


def fixture():
    config = configured()
    config['sqlAdministration'] = {'entraDbaGroupId': str(UUID(int=70, version=4)), 'entraDbaGroupName': 'Synthetic DBA Group'}
    base = '/subscriptions/' + config['subscriptionId']
    stem, groups = config['resourceStem'], config['resourceGroupNames']
    identity = base + '/resourceGroups/' + groups['id'] + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/'
    broker = {
        'applicationName': 'ca-' + stem + '-credentials', 'resourceGroup': groups['svc'],
        'sqlServer': 'sql-' + stem + '.database.windows.net', 'database': 'sqldb-' + stem + '-credentials',
        'runtimeIdentity': {'id': identity + 'id-' + stem + '-credential-broker', 'name': 'id-' + stem + '-credential-broker',
                            'principalId': '12345678-1234-4234-8234-123456789001',
                            'clientId': '12345678-1234-4234-8234-123456789002'},
        'schemaIdentity': {'id': identity + 'id-' + stem + '-credential-schema', 'name': 'id-' + stem + '-credential-schema',
                           'principalId': '12345678-1234-4234-8234-123456789003',
                           'clientId': '12345678-1234-4234-8234-123456789004'},
        'reconcileIdentity': {'id': identity + 'id-' + stem + '-credential-reconcile', 'name': 'id-' + stem + '-credential-reconcile',
                              'principalId': str(UUID(int=71, version=4)), 'clientId': str(UUID(int=72, version=4))},
        'environmentName': 'cae-' + stem + '-broker', 'registryName': 'cr' + stem.replace('-', '') + 'app',
        'brokerKeySecretUri': 'https://vault.invalid/secrets/key', 'oidcSecrets': [],
        'apimPrincipalId': '12345678-1234-4234-8234-123456789005',
    }
    server_id = base + '/resourceGroups/' + groups['svc'] + '/providers/Microsoft.Sql/servers/sql-' + stem
    broker['databaseId'] = server_id + '/databases/' + broker['database']
    roles = base + '/providers/Microsoft.Authorization/roleDefinitions/'
    foundation = {field: copy.deepcopy(broker[field]) for field in ('runtimeIdentity', 'schemaIdentity', 'reconcileIdentity', 'databaseId')}
    foundation.update(sqlServerId=server_id, databaseName=broker['database'], credentialManagerRoleIds={
        'broker': roles + str(UUID(int=73, version=4)), 'reconcile': roles + str(UUID(int=74, version=4))})
    foundation.update(resourceGroup=groups['svc'], apimName=apim_name(config), brokerEnvironmentName=broker['environmentName'])
    oidc_name = 'id-' + stem + '-credential-oidc'
    foundation['credentialOidcIdentity'] = {'id': identity + oidc_name, 'name': oidc_name,
        'clientId': str(UUID(int=75, version=4)), 'principalId': str(UUID(int=76, version=4))}
    state = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')}
    state['outputs'] = {'credentialBroker': broker, 'gatewayFoundation': foundation, 'managementVm': {
        'id': base + '/resourceGroups/' + groups['maint'] + '/providers/Microsoft.Compute/virtualMachines/vm-' + stem + '-management'}}
    return config, state


def ok(body=None, code=200):
    return {'statusCode': code, 'body': copy.deepcopy(body or {})}


class BuildTransport(BuildArm):
    def __init__(self, config, state, source_hash, **kwargs):
        super().__init__(config, image.build_targets(config, state), source_hash, image.MARKER, **kwargs)


class InitialDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(build_worker, '_key', return_value='synthetic-public-key'))

    def test_source_bundle_excludes_local_secrets_and_is_stable_across_line_endings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app = root / 'apps/credential-broker'
            (app / 'credential_broker').mkdir(parents=True)
            (app / 'sql').mkdir()
            files = {'Dockerfile', 'requirements.txt', 'credential_broker/app.py', 'sql/001.sql',
                     'credential_broker/codex_models.json', 'credential_broker/codex_models.LICENSE.txt'}
            for name in files:
                (app / name).write_bytes(b'public\r\n')
            (app / 'secret.txt').write_text('must-not-travel')
            (app / 'credential_broker/local-session.json').write_text('must-not-travel')
            data, source_hash = image.source_bundle(root)
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
                self.assertEqual(set(archive.getnames()), files)
            (app / 'Dockerfile').write_bytes(b'public\n')
            self.assertEqual(image.source_bundle(root), (data, source_hash))

    def test_codex_metadata_and_license_ship_with_the_catalog_handler(self):
        data, _ = image.source_bundle()
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            self.assertIn('credential_broker/codex_catalog.py', archive.getnames())
            catalog = json.load(archive.extractfile('credential_broker/codex_models.json'))
            source = ROOT / 'apps/credential-broker/credential_broker/codex_models.json'
            self.assertEqual(catalog, json.loads(source.read_text(encoding='utf-8')))
            slugs = [item['slug'] for item in catalog['models']]
            self.assertEqual(len(slugs), len(set(slugs)))
            self.assertTrue({'gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-5.5'} <= set(slugs))
            self.assertIn(b'Copyright 2025 OpenAI', archive.extractfile('credential_broker/codex_models.LICENSE.txt').read())

    def test_idle_cleanup_schema_is_included_in_the_same_broker_image(self):
        data, _ = image.source_bundle()
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            path = 'sql/003_idle_connection_cleanup.sql'
            self.assertIn(path, archive.getnames())
            self.assertEqual(archive.extractfile(path).read(),
                             (ROOT / 'apps/credential-broker' / path).read_bytes().replace(b'\r\n', b'\n'))
            self.assertIn(b"Version=3", archive.extractfile(path).read())

    def test_user_caller_contract_and_schema_ship_together_without_test_sources(self):
        data, _ = image.source_bundle()
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            for path in ('credential_broker/caller.py', 'sql/004_verified_user_caller.sql'):
                self.assertIn(path, archive.getnames())
                self.assertEqual(archive.extractfile(path).read(),
                                 (ROOT / 'apps/credential-broker' / path).read_bytes().replace(b'\r\n', b'\n'))
            self.assertNotIn('tests/test_verified_user_caller.py', archive.getnames())
            self.assertIn(b'Version=4', archive.extractfile('sql/004_verified_user_caller.sql').read())

    def test_build_receipt_reuse_requires_same_source_environment_and_successful_cleanup(self):
        config, state = fixture()
        targets = image.build_targets(config, state)
        receipt = {'status': 'built', 'workerPurpose': targets['repository'], 'imageDigest': DIGEST,
                   'sourceSha256': 'a' * 64, 'temporaryResourcesRemoved': True,
                   'registryGeneration': {'resourceId': targets['registryId'].casefold(), 'createdAt': '2026-01-01T00:00:00.1234567Z'}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'build.json'
            path.write_text(json.dumps(receipt))
            self.assertEqual(image.reusable_image(config, state, 'a' * 64, path, transport=BuildTransport(config, state, 'a' * 64)), DIGEST)
            for field, invalid in (('status', 'failed'), ('sourceSha256', 'b' * 64),
                                   ('workerPurpose', 'portal'),
                                   ('imageDigest', 'latest'), ('temporaryResourcesRemoved', False)):
                with self.subTest(field=field):
                    path.write_text(json.dumps({**receipt, field: invalid}))
                    self.assertIsNone(image.reusable_image(config, state, 'a' * 64, path, transport=BuildTransport(config, state, 'a' * 64)))

    def test_cleanup_targets_the_same_job_names_as_deployment(self):
        config, state = fixture()
        names = deploy.resource_names(config)
        environment = deploy.broker_environment_id(config)
        prefix = deploy.group_scope(config) + '/providers/Microsoft.App/'
        expected = [prefix + 'jobs/' + names['reconcileJob'], prefix + 'jobs/' + names['schemaJob'],
                    prefix + 'containerApps/' + names['application']]
        class Transport:
            def request(self, method, path, body=None, headers=None):
                target = path.split('?')[0]
                if target not in expected:
                    return ok({'error': {'code': 'ResourceNotFound'}}, code=404)
                kind = 'containerApps' if '/containerApps/' in target else 'jobs'
                return ok({'id': target, 'name': target.rsplit('/', 1)[-1],
                    'type': 'Microsoft.App/' + kind, 'location': config['location'],
                    'tags': {'azd-product': config['productName'], 'azd-env-name': config['environmentName']},
                    'properties': {'environmentId': environment}})
        self.assertEqual(cleanup._credential_apps_preflight(config, state, Transport(), environment), expected)

    def test_nested_template_error_codes_are_visible_without_printing_response_values(self):
        class Transport:
            def request(self, *args):
                return ok({'error': {'code': 'InvalidTemplateDeployment', 'message': 'private configuration',
                    'details': [{'code': 'ValidationForResourceFailed', 'details': [{'code': 'ContainerAppInvalidName'}]}]}}, code=400)
        with self.assertRaisesRegex(ValueError, 'InvalidTemplateDeployment > ValidationForResourceFailed > ContainerAppInvalidName') as failure:
            image.checked(Transport(), 'PUT', '/fixture', {}, label='Deploy')
        self.assertNotIn('private configuration', str(failure.exception))


    def test_build_uses_private_registry_builtin_role_and_removes_only_own_temporary_resources(self):
        config, state = fixture()
        data, source_hash = image.source_bundle()
        transport = BuildTransport(config, state, source_hash)
        records = []
        digest = image.build_image(config, state, transport, data=data, source_hash=source_hash,
            record=lambda value: records.append(copy.deepcopy(value)), progress=lambda *a, **k: None)
        self.assertEqual(digest, DIGEST)
        self.assertTrue(records[-1]['temporaryResourcesRemoved'])
        self.assertEqual(records[-1]['registryGeneration'], {'resourceId': transport.targets['registryId'].casefold(), 'createdAt': '2026-01-01T00:00:00.1234567Z'})
        self.assertEqual(transport.present, set())
        puts = [(path, body) for method, path, body in transport.calls if method == 'PUT']
        role_path, role = next(item for item in puts if '/roleAssignments/' in item[0])
        self.assertTrue(role_path.startswith(transport.targets['registryId'] + '/providers/Microsoft.Authorization/roleAssignments/'))
        self.assertTrue(role['properties']['roleDefinitionId'].endswith('/' + build_worker.ACR_WRITER))
        self.assertTrue(role['properties']['condition'].endswith("StringEqualsIgnoreCase 'credential-broker'))"))
        self.assertNotIn('portal', role['properties']['condition'])
        self.assertFalse(any('/roleDefinitions' in path for method, path, body in transport.calls if method != 'GET'))
        self.assertFalse(any(path.split('?')[0] == transport.targets['registryId'] for method, path, body in transport.calls if method != 'GET'))
        operation, payload = next(item for item in puts if '/runCommands/work?' in item[0])
        script = payload['properties']['source']['script']
        self.assertNotIn('-management/', operation)
        self.assertNotIn('__SOURCE_BASE64__', script)
        self.assertNotIn('--password-stdin', script)
        self.assertNotIn('/metadata/identity/', script)
        _, pushed = next(item for item in puts if '/runCommands/push?' in item[0])
        push_script = pushed['properties']['source']['script']
        self.assertIn('--password-stdin', push_script)
        self.assertIn("'msi_res_id': '" + records[-1]['workerIdentityId'] + "'", push_script)
        self.assertNotIn('docker build ', push_script)
        self.assertNotIn('docker run ', push_script)
        self.assertNotIn('entra-client-secret', script)
        self.assertEqual(payload['properties']['timeoutInSeconds'], 2400)

    def test_allowed_404_error_document_is_absence_but_403_still_fails(self):
        class Missing:
            def request(self, *args):
                return ok({'error': {'code': 'ResourceNotFound', 'message': 'Not found'}}, code=404)
        self.assertEqual(image.checked(Missing(), 'GET', '/fixture', allowed=(200, 404), label='Read build'), {})
        class Forbidden:
            def request(self, *args):
                return ok({'error': {'code': 'AuthorizationFailed', 'message': 'Private response'}}, code=403)
        with self.assertRaisesRegex(ValueError, 'HTTP 403: AuthorizationFailed') as failure:
            image.checked(Forbidden(), 'GET', '/fixture', allowed=(200, 404), label='Read build')
        self.assertNotIn('Private response', str(failure.exception))

    def test_build_failure_never_grants_temporary_role_and_returns_safe_stage(self):
        config, state = fixture()
        transport = BuildTransport(config, state, 'b' * 64, failed=True)
        records = []
        with self.assertRaisesRegex(ValueError, 'image-build'):
            image.build_image(config, state, transport, data=b'public', source_hash='b' * 64,
                record=lambda value: records.append(copy.deepcopy(value)), progress=lambda *a, **k: None)
        self.assertTrue(records[-1]['temporaryResourcesRemoved'])
        self.assertEqual(records[-1]['registryGeneration'], {'resourceId': transport.targets['registryId'].casefold(), 'createdAt': '2026-01-01T00:00:00.1234567Z'})
        self.assertEqual(transport.present, set())
        self.assertFalse(any(method == 'PUT' and ('/roleAssignments/' in path or '/runCommands/push?' in path)
                             for method, path, _ in transport.calls))

    def test_cleanup_failure_is_not_reported_as_success(self):
        config, state = fixture()
        transport = BuildTransport(config, state, 'b' * 64, cleanup_failed=True)
        records = []
        with self.assertRaisesRegex(ValueError, 'cleanup did not finish'):
            image.build_image(config, state, transport, data=b'public', source_hash='b' * 64,
                record=lambda value: records.append(copy.deepcopy(value)), progress=lambda *a, **k: None)
        self.assertFalse(records[-1]['temporaryResourcesRemoved'])
        self.assertIn(records[-1]['temporaryRoleId'], transport.present)

    def test_pending_build_reaches_the_wait_limit_without_duplicate_start(self):
        config, state = fixture()
        transport = BuildTransport(config, state, 'b' * 64, pending=True)
        clock = [0]
        def pause(seconds):
            clock[0] += seconds
        with self.assertRaisesRegex(ValueError, 'wait limit'):
            image.build_image(config, state, transport, data=b'public', source_hash='b' * 64,
                record=lambda value: None, progress=lambda *a, **k: None, timeout=15,
                monotonic=lambda: clock[0], sleep=pause)
        self.assertEqual(sum(method == 'PUT' and '/runCommands/work?' in path for method, path, _ in transport.calls), 1)
        self.assertFalse(transport.present)

    def test_unverified_digest_or_wrong_source_cannot_be_deployed(self):
        for value in ({'status': 'built', 'sourceSha256': 'other', 'imageDigest': DIGEST},
                      {'status': 'built', 'sourceSha256': 'hash', 'imageDigest': 'latest'}):
            with self.assertRaisesRegex(ValueError, 'verified digest'):
                image.parse_build_result({'executionState': 'Succeeded', 'exitCode': 0,
                    'output': image.MARKER + json.dumps(value)}, 'hash')


    def test_readiness_waits_for_new_healthy_revision(self):
        config, _ = fixture()
        environment = deploy.broker_environment_id(config)
        responses = iter([
            ok({'properties': {'managedEnvironmentId': environment, 'latestRevisionName': 'broker--new', 'latestReadyRevisionName': 'broker--old'}}),
            ok({'properties': {'managedEnvironmentId': environment, 'latestRevisionName': 'broker--new', 'latestReadyRevisionName': 'broker--new'}}),
            ok({'properties': {'healthState': 'Healthy', 'provisioningState': 'Provisioned', 'runningState': 'Running'}}),
        ])
        class Transport:
            def request(self, *args):
                return next(responses)
        waits = []
        deploy.wait_for_application(config, Transport(), sleep=waits.append)
        self.assertEqual(waits, [10])

    def test_sync_waits_for_patch_to_replace_the_previous_broker_revision(self):
        config, _ = fixture()
        def revision(name):
            return ok({'properties': {'managedEnvironmentId': deploy.broker_environment_id(config),
                                      'latestRevisionName': name, 'latestReadyRevisionName': name}})
        transport = mock.Mock()
        transport.request.side_effect = [
            revision('broker--old'), revision('broker--new'),
            ok({'properties': {'healthState': 'Healthy', 'provisioningState': 'Provisioned',
                               'runningState': 'Running'}})]
        waits = []
        deploy.wait_for_application(config, transport, sleep=waits.append, previous_revision='broker--old')
        self.assertEqual(waits, [10])
        self.assertIn('/revisions/broker--new?', transport.request.call_args.args[1])

    def test_readiness_checks_catalog_in_application_and_healthy_revision(self):
        config, _ = fixture()
        catalog = json.dumps({'schemaVersion': 1, 'models': [
            {'name': 'synthetic-deployment', 'model': 'synthetic-base', 'version': '1'},
        ]})
        def template(values):
            return {'containers': [{'env': [{'name': 'FOUNDRY_RESPONSES_CATALOG', 'value': value}
                                            for value in values]}]}

        for source in ('application', 'revision'):
            for values in ([catalog], [], ['old-catalog'], [catalog, catalog]):
                with self.subTest(source=source, entries=len(values), matches=values == [catalog]):
                    app = {'managedEnvironmentId': deploy.broker_environment_id(config),
                           'latestRevisionName': 'broker--new', 'latestReadyRevisionName': 'broker--new',
                           'template': template(values if source == 'application' else [catalog])}
                    revision = {'healthState': 'Healthy', 'provisioningState': 'Provisioned',
                                'runningState': 'Running',
                                'template': template(values if source == 'revision' else [catalog])}
                    transport = mock.Mock()
                    transport.request.side_effect = [ok({'properties': app}), ok({'properties': revision})]
                    if values == [catalog]:
                        deploy.wait_for_application(config, transport, expected_catalog=catalog)
                    else:
                        with self.assertRaisesRegex(ValueError, 'catalog differs'):
                            deploy.wait_for_application(config, transport, expected_catalog=catalog)
                    self.assertEqual([call.args[0] for call in transport.request.call_args_list], ['GET', 'GET'])

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bash'),
                         'Guest build execution requires Bash on POSIX')
    def test_guest_build_pipeline_and_failure_cleanup_with_stubbed_docker(self):
        config, state = fixture()
        data, source_hash = image.source_bundle()
        targets = image.build_targets(config, state)
        script = image.render_build_script(config, targets, data, source_hash, 'build-' + 'a' * 32)
        for failure_stage in (None, 'image-build', 'image-startup-check'):
            with self.subTest(failure_stage=failure_stage), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                bin_dir = root / 'bin'
                bin_dir.mkdir()
                def executable(name, body):
                    path = bin_dir / name
                    path.write_text('#!/usr/bin/env bash\nset -eu\n' + body + '\n')
                    path.chmod(0o700)
                executable('flock', r"""
test "$#" -eq 2
test "$1" = -n
test "$2" = 9
: >&9
printf '%s\n' flock >> "$MOCK_CALLS"
""")
                executable('systemctl', 'exit 0')
                executable('python3', 'if [[ "$1" == */registry-login.py ]]; then printf mock-private-token; '
                           'else exec ' + shlex.quote(sys.executable) + ' "$@"; fi')
                executable('docker', '''
printf '%s\\n' "$1" >> "$MOCK_CALLS"
if [ "$1" = build ]; then
    [ "${MOCK_BUILD_FAILURE:-}" != 1 ] || exit 1
    source="${@: -1}"
    test -s "$source/credential_broker/app.py"
    test -s "$source/sql/001_initial.sql"
elif [ "$1" = run ]; then
    [ "${MOCK_STARTUP_FAILURE:-}" != 1 ] || exit 1
    [ "$2" = --rm ] && [ "$3" = --network ] && [ "$4" = none ]
elif [ "$1" = login ]; then
    IFS= read -r value || true
    [ "$value" = mock-private-token ]
elif [ "$1" = image ] && [ "$2" = inspect ]; then
    printf '%s\\n' "sha256:''' + ('b' * 64) + '''"
fi
''')
                # Only VM-specific root/OS/lock/tmp paths are substituted. The flock stub checks the lock invocation.
                # Source archive, Docker build/check and shell cleanup execute unchanged.
                lock_redirect = 'exec 9>/run/lock/egakumi-private-image.lock'
                work_template = '/var/tmp/egakumi-credential-broker-image.XXXXXXXX'
                self.assertIn(lock_redirect, script)
                self.assertIn(work_template, script)
                guest = script.replace('[ "$EUID" = 0 ]', ':').replace('. /etc/os-release', 'ID=ubuntu; VERSION_ID=24.04')
                guest = guest.replace(lock_redirect, 'exec 9>' + shlex.quote(str(root / 'lock')))
                guest = guest.replace(work_template, shlex.quote(str(root / 'work.XXXXXXXX')))
                environment = {**os.environ, 'PATH': str(bin_dir) + ':' + os.environ['PATH'],
                               'MOCK_BUILD_FAILURE': '1' if failure_stage == 'image-build' else '0',
                               'MOCK_STARTUP_FAILURE': '1' if failure_stage == 'image-startup-check' else '0',
                               'MOCK_CALLS': str(root / 'docker-calls')}
                result = subprocess.run(['bash'], input=guest, text=True, capture_output=True, env=environment, timeout=30)
                self.assertEqual(result.returncode, 1 if failure_stage else 0, result.stderr)
                self.assertNotIn('mock-private-token', result.stdout + result.stderr)
                self.assertEqual(list(root.glob('work.*')), [])
                calls = (root / 'docker-calls').read_text().splitlines()
                self.assertEqual(calls[:1], ['flock'])
                if failure_stage:
                    self.assertIn('"stage":"' + failure_stage + '"', result.stdout)
                    self.assertNotIn('push', calls)
                else:
                    from deployment.helpers.image_build import parse_local_build_result
                    image_id = parse_local_build_result(
                        {'executionState': 'Succeeded', 'exitCode': 0, 'output': result.stdout},
                        source_hash, marker=image.MARKER, label='Credential')
                    self.assertEqual(image_id, 'sha256:' + 'b' * 64)
                    self.assertNotIn('push', calls)
                    self.assertNotIn('login', calls)


class BrokerPlanComparisonTests(unittest.TestCase):
    def plan(self, count, *, name='receipts', database=False):
        scope = f'/subscriptions/{UUID(int=81, version=4)}/resourceGroups/rg-synthetic/providers'
        kind = 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases'
        path = f'{scope}/Microsoft.DocumentDB/databaseAccounts/synthetic/sqlDatabases'
        resource = {'id': name, 'statistics': [{'documentCount': count}]}
        if not database:
            kind += '/containers'
            path += '/masking/containers'
            resource['partitionKey'] = {'kind': 'Hash', 'version': 2, 'paths': ['/pk']}
        path += '/' + name
        response = ok({'type': kind, 'id': path, 'properties': {'resource': resource}})
        response['headers'] = {'ETag': '"initial"'}
        return {'snapshot': {path: response}}

    def test_receipt_statistics_can_change_without_mutating_either_snapshot(self):
        prepared, current = self.plan(1), self.plan(2)
        self.assertTrue(deploy._broker_plan_matches(current, prepared))
        self.assertEqual(prepared, self.plan(1))
        self.assertEqual(current, self.plan(2))

    def test_receipt_configuration_and_etag_changes_are_detected(self):
        for field in ('partitionKey', 'defaultTtl', 'etag'):
            with self.subTest(field=field):
                current = self.plan(2)
                response, = current['snapshot'].values()
                resource = response['body']['properties']['resource']
                if field == 'partitionKey':
                    resource['partitionKey']['paths'] = ['/other']
                elif field == 'defaultTtl':
                    resource['defaultTtl'] = 300
                else:
                    response['headers']['ETag'] = '"changed"'
                self.assertFalse(deploy._broker_plan_matches(current, self.plan(1)))

    def test_statistics_on_other_containers_and_databases_still_matter(self):
        for options in ({'name': 'other'}, {'database': True}):
            with self.subTest(**options):
                self.assertFalse(deploy._broker_plan_matches(self.plan(2, **options), self.plan(1, **options)))


if __name__ == '__main__':
    unittest.main()
