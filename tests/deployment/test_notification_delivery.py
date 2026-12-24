"""監視ジョブに依存しない標準メール経路の合成検証。"""

import unittest

from tests.deployment.test_notification_email import EmailExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class NotificationDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('infra/modules/monitoring/notification-delivery.bicep')
        cls.resources = {r['type']: r for r in template_resources(cls.template)}

    def setUp(self):
        self.addresses = ['monitor@example.com', 'oncall@example.com']
        self.params = {'stem': 'sample', 'contact': {'operatorEmailAddresses': self.addresses}}
        self.reader = EmailExpression('[true()]', self.template['variables'])
        self.props = self.resources['Microsoft.Insights/actionGroups']['properties']

    def test_secure_contacts_are_used_for_emergencies(self):
        self.assertEqual(self.template['parameters']['contact']['type'], 'secureObject')
        self.assertFalse(self.template.get('outputs'))
        self.assertTrue(self.props['enabled'])
        receivers, = self.props['copy']
        self.assertTrue(receivers['input']['useCommonAlertSchema'])
        self.assertEqual(receivers['name'], 'emailReceivers')
        self.assertEqual([self.reader.resolve(receivers['input']['emailAddress'], self.params, i)
                          for i in range(self.reader.resolve(receivers['count'], self.params))], self.addresses)

    def test_empty_list_of_addresses_is_rejected(self):
        self.addresses.clear()
        with self.assertRaises(ValueError):
            self.reader.resolve(self.props['copy'][0]['count'], self.params)
