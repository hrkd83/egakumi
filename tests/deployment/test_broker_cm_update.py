"""合成 ARM 応答とメモリ上の記録で Broker のイメージ更新・再開を検証する。"""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operations import broker_cm_update as cm
from tests.deployment.test_broker_workload import (
    CONFIG, IMAGE, REVISION, _container, _fixture,
)


TARGET = IMAGE.split('@')[0] + '@sha256:' + 'b' * 64
SOURCE = 'c' * 64
NEXT = REVISION + '-next'


class BrokerUpdateTests(unittest.TestCase):
    """実際の照合を通し、外部アクセスと保護ファイル操作だけを置き換える。"""

    def setUp(self):
        self.plan, resources = _fixture()
        self.plan['sourceSha256'] = SOURCE
        self.revision = resources['revision']
        self.ids = [resources[key]['id'] for key in ('schema', 'reconcile', 'app')]
        self.live = {row['id']: row for row in resources.values()}
        for rid in self.ids:
            row = self.live[rid]
            row.setdefault('identity', {'type': 'UserAssigned'})
            props = row['properties']
            props.setdefault('configuration', {'activeRevisionsMode': 'Single'})
            props.update(environmentId='synthetic', workloadProfileName='Consumption')
            _container(row)['env'] = [{'name': 'SYNTHETIC', 'value': 'keep'}]

        self.args = SimpleNamespace(
            execute=True, resume=False, previous_build='synthetic',
            previous_commit='a' * 40, target_commit='b' * 40,
        )
        self.checkpoint = mock.Mock(spec=Path)
        self.checkpoint.exists.return_value = False
        self.ctx = mock.Mock(config=CONFIG, state={}, transport=object())
        self.ctx.workspace.state = Path('synthetic-state')
        self.ctx.workspace.checked.return_value = self.checkpoint
        self.ctx.save_private.side_effect = self._save
        self.ctx.verify_resource.side_effect = lambda rid, *_: deepcopy(self.live[rid])
        self.ctx.request.side_effect = self._request
        self.patches = []
        self.fail_at = None
        self.job_status = 'Succeeded'

        def patch(name):
            return self.enterContext(mock.patch.object(cm, name))

        self.images = patch('_images')
        self.images.return_value = (IMAGE, TARGET, REVISION, SOURCE)
        self.prepare = patch('prepare_broker_only_update')
        self.prepare.side_effect = lambda *_: deepcopy(self.plan)
        self.wait = patch('wait_for_application')
        patch('check_private_permissions')

    def _save(self, path, checkpoint):
        self.assertIs(path, self.checkpoint)
        self.assertFalse(path.exists())
        path.read_text.return_value = json.dumps(checkpoint)
        path.exists.return_value = True
        return path

    def _request(self, method, rid, version, body=None):
        self.assertEqual(version, cm.APP_API)
        if method == 'GET':
            jobs = [job + '/executions' for job in self.ids[:2]]
            self.assertIn(rid, jobs)
            schema = rid == jobs[0]
            run = {'id': rid + '/run', 'properties': {
                'startTime': '01', 'endTime': '02', 'status': self.job_status,
                'template': {'containers': [{
                    'name': 'schema' if schema else 'reconcile', 'image': IMAGE,
                    'command': ['python', '-m', 'credential_broker.cli'],
                    'args': ['migrate'] if schema else ['reconcile', '--execute'],
                }]},
            }}
            return {'statusCode': 200, 'body': {'value': [run]}}
        self.assertEqual(method, 'PATCH')
        self.assertTrue(self.checkpoint.exists())
        self.patches.append(rid)
        expected = {**_container(self.live[rid]), 'image': TARGET}
        self.assertEqual(body, {'properties': {'template': {'containers': [expected]}}})
        if rid == self.fail_at:
            return {'statusCode': 409}
        _container(self.live[rid])['image'] = TARGET
        if rid == self.ids[2]:
            self.live[rid]['properties'].update(
                latestRevisionName=NEXT, latestReadyRevisionName=NEXT)
            snapshot = self.plan['snapshot']
            suffix = '?api-version=' + cm.APP_API
            response = snapshot.pop(self.revision['id'] + suffix)
            self.revision['id'] = rid + '/revisions/' + NEXT
            _container(self.revision)['image'] = TARGET
            snapshot[self.revision['id'] + suffix] = response
        return {'statusCode': 202}

    def _update(self):
        return cm.update(self.ctx, self.args, progress=lambda _: None)

    def test_plan_only_reads(self):
        self.args.execute = False
        self.assertEqual(self._update(), 'planned')
        self.assertFalse(self.patches)
        self.ctx.save_private.assert_not_called()
        self.ctx.record.assert_not_called()

    def test_active_job_on_next_page_stops_deployment(self):
        self.ctx.transport = mock.Mock()
        link = 'https://management.azure.com' + self.ids[0] + '/executions?api-version=' + cm.APP_API
        page = self._request('GET', self.ids[0] + '/executions', cm.APP_API)
        self.ctx.request.side_effect = None
        self.ctx.request.return_value = page
        page['body']['nextLink'] = link + '&skipToken=synthetic'
        self.ctx.transport.request.return_value = {
            'statusCode': 200, 'body': {'value': [{'properties': {'status': 'Running'}}]}}
        with self.assertRaises(cm.OperationError):
            self._update()
        self.ctx.transport.request.assert_called_once_with('GET', page['body']['nextLink'])
        self.ctx.save_private.assert_not_called()

    def test_never_follows_another_job_or_host(self):
        self.ctx.transport = mock.Mock()
        self.ctx.request.side_effect = None
        for server, path in (('other.invalid', self.ids[0]), ('management.azure.com', self.ids[1])):
            link = 'https://' + server + path + '/executions?api-version=' + cm.APP_API
            self.ctx.request.return_value = {'statusCode': 200, 'body': {'value': [], 'nextLink': link}}
            with self.assertRaises(cm.OperationError):
                self._update()
        self.ctx.transport.request.assert_not_called()

    def test_only_three_image_patches_then_reject_duplicate(self):
        self.assertEqual(self._update(), 'ready')
        self.assertEqual(self.patches, self.ids)
        self.wait.assert_called_once()
        receipt = self.ctx.record.call_args.args[1]
        self.assertEqual(receipt['revision'], NEXT)
        self.assertIs(receipt['schemaJobStarted'], False)
        with self.assertRaises(cm.OperationError):
            self._update()
        self.args.resume = True
        self.assertEqual(self._update(), 'ready')
        self.assertEqual(self.patches, self.ids)
        self.ctx.save_private.assert_called_once()

    def test_stop_before_writes_on_active_job_or_changed_evidence(self):
        for status in ('Running', 'Failed'):
            self.job_status = status
            with self.subTest(status=status), self.assertRaises(cm.OperationError):
                self._update()
        self.job_status = 'Succeeded'
        self.images.side_effect = [
            self.images.return_value, (IMAGE, TARGET, REVISION, 'other'),
        ]
        with self.assertRaises(cm.OperationError):
            self._update()
        self.ctx.save_private.assert_not_called()
        self.assertFalse(self.patches)

    def test_final_read_detects_later_changes_to_an_updated_job(self):
        def prepare(*_):
            if self.patches:
                self.live[self.ids[0]]['tags'] = {'changed': 'yes'}
            return deepcopy(self.plan)

        self.prepare.side_effect = prepare
        with self.assertRaises(cm.OperationError):
            self._update()
        self.assertEqual(self.patches, self.ids)
        self.assertNotEqual(self.ctx.record.call_args.args[1]['status'], 'ready')

    def test_resume_only_application_if_both_jobs_already_changed(self):
        self.fail_at = self.ids[2]
        with self.assertRaises(cm.OperationError):
            self._update()
        self.fail_at = None
        self.patches.clear()
        self.args.resume = True
        self.assertEqual(self._update(), 'ready')
        self.assertEqual(self.patches, self.ids[2:])

    def test_resume_only_missing_changes_after_partial_failure(self):
        self.fail_at = self.ids[1]
        with self.assertRaises(cm.OperationError):
            self._update()
        self.assertEqual(self.patches, self.ids[:2])
        self.fail_at = None
        self.patches.clear()
        with self.assertRaises(cm.OperationError):
            self._update()
        self.args.resume = True
        self.assertEqual(self._update(), 'ready')
        self.assertEqual(self.patches, self.ids[1:])
        self.ctx.save_private.assert_called_once()

    def test_resume_rejects_nonprefix_or_changed_settings(self):
        self.fail_at = self.ids[2]
        with self.assertRaises(cm.OperationError):
            self._update()
        self.patches.clear()
        self.args.resume = True
        first = self.live[self.ids[0]]
        _container(first)['image'] = IMAGE
        with self.assertRaises(cm.OperationError):
            self._update()
        _container(first)['image'] = TARGET
        first['tags'] = {'changed': 'yes'}
        with self.assertRaises(cm.OperationError):
            self._update()
        self.assertFalse(self.patches)

    def test_change_stops_if_settings_drift_before_or_after_patch(self):
        rid = self.ids[0]
        before = deepcopy(self.live[rid])
        fingerprint = cm._fingerprint(before)
        self.checkpoint.exists.return_value = True
        for after in (False, True):
            with self.subTest(after=after):
                changed = deepcopy(before)
                _container(changed)['env'] = []
                if after:
                    _container(changed)['image'] = TARGET
                reads = [before, changed] if after else [changed]
                self.ctx.verify_resource.side_effect = reads
                with self.assertRaises(cm.OperationError):
                    cm._change(self.ctx, 'schemaJob', rid, IMAGE, TARGET,
                               fingerprint)
                self.assertEqual(self.patches, [rid] if after else [])
