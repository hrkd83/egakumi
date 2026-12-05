"""有効な構築入力から作るACA名を、配備・実行待機・撤去のPython参照へ照合する。"""
import unittest
from unittest import mock

from tests.support.arm_helpers import ArmExpression
from tests.support.bicep_helpers import compile_bicep, template_resources
from tests.support.configuration_fixtures import fixture
from tests import REPOSITORY

ROOT = REPOSITORY
from deployment import deploy_portal
from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.credential_pools import resource_names as broker_names
from deployment.helpers.portal_resources import resource_names as portal_names


class ApplicationResourceNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.broker = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        cls.portal_sql = compile_bicep('apps/portal/deploy/schema-job.bicep')
        cls.portal = compile_bicep('infra/modules/container-apps/portal-platform.bicep')

    def configurations(self):
        for product, environment, length in (('sample', 'dev', 10), ('sample', 'qa-1', 11),
                                             ('egakumi', 'prod', 12), ('egakumi', 'test', 12), ('p' * 12, 'test', 17)):
            raw = fixture()
            raw['productName'], raw['environmentName'] = product, environment
            config = normalize_configuration(raw)
            self.assertEqual(len(config['resourceStem']), length)
            self.assertLessEqual(len(config['resourceStem'].replace('-', '')), 16)
            yield config

    def test_compiled_names_match_python_and_stay_below_the_cli_job_limit(self):
        """既定productionと最大長を含む入力を、そのまま固定の用途名へ連結する。"""
        for config in self.configurations():
            stem = config['resourceStem']
            with self.subTest(stem=stem):
                parameters = {'stem': stem}
                broker = broker_names(config)
                portal = portal_names(config)
                expected_broker = {broker['application'], broker['schemaJob'], broker['reconcileJob']}
                actual_broker = {ArmExpression(item['name']).evaluate(parameters, 0)
                                 for item in template_resources(self.broker)
                                 if item['type'].lower() in ('microsoft.app/containerapps', 'microsoft.app/jobs')}
                self.assertEqual(actual_broker, expected_broker)
                job, = [item for item in template_resources(self.portal_sql)
                        if item['type'].lower() == 'microsoft.app/jobs']
                actual_portal_jobs = [ArmExpression(job['name']).evaluate(parameters, 0)]
                self.assertEqual(actual_portal_jobs, [portal['schemaJob']])
                application = ArmExpression(self.portal['variables']['applicationName']).evaluate(parameters, 0)
                app, = [item for item in template_resources(self.portal)
                        if item['type'].lower() == 'microsoft.app/containerapps']
                self.assertEqual(ArmExpression(app['name']).evaluate({'__variables': {'applicationName': application}}, 0), application)
                self.assertEqual(application, 'ca-' + stem + '-portal')
                for name in {*actual_broker, *actual_portal_jobs, application}:
                    self.assertLessEqual(len(name), 32)
                    self.assertRegex(name, r'^[a-z][a-z0-9-]*[a-z0-9]$')
                    self.assertNotIn('--', name)
                for name in (broker['schemaJob'], broker['reconcileJob'], *actual_portal_jobs):
                    self.assertLess(len(name), 32)

    def test_portal_execution_wait_reads_the_same_schema_job_name(self):
        for config in self.configurations():
            with self.subTest(stem=config['resourceStem']):
                transport = mock.Mock()
                transport.request.return_value = {'statusCode': 200, 'body': {'properties': {'status': 'Succeeded'}}}
                deploy_portal.wait_schema(config, 'synthetic-execution', transport)
                target = (deploy_portal.group_scope(config) + '/providers/Microsoft.App/jobs/'
                          + portal_names(config)['schemaJob'] + '/executions/synthetic-execution?api-version=' + deploy_portal.APP_API)
                transport.request.assert_called_once_with('GET', target, None)


if __name__ == '__main__':
    unittest.main()
