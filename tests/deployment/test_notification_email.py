"""通知用ドメインの準備と接続を合成 ARM 応答で検証する。"""

import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class EmailExpression(PolicyExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] in ('fail', 'toLower', 'resourceId'):
            args = [self.evaluate(parameters, index, arg, bindings) for arg in tree[2]]
            if tree[1] == 'fail':
                raise ValueError(args[0])
            if tree[1] == 'toLower':
                return args[0].lower()
            return tuple(args)
        return super().evaluate(parameters, index, tree, bindings)


class NotificationEmailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prepare = compile_bicep('infra/modules/monitoring/notification-email.bicep')
        cls.link = compile_bicep('infra/modules/monitoring/notification-email-link.bicep')

    def setUp(self):
        self.states = {name: {'status': 'Verified'} for name in ('Domain', 'SPF', 'DKIM', 'DKIM2')}
        self.domain = {'domainManagement': 'CustomerManaged', 'verificationStates': self.states}
        self.references = {
            ('Microsoft.Communication/emailServices', 'email-example'): {'dataLocation': 'Japan'},
            ('Microsoft.Communication/emailServices/domains', 'email-example', 'alerts.example.com'): self.domain,
        }

    def render(self, phase='prepare', **values):
        template = {'prepare': self.prepare, 'link': self.link}[phase]
        params = {k: v['defaultValue'] for k, v in template['parameters'].items() if 'defaultValue' in v}
        params.update(emailServiceName='email-example', communicationServiceName='acs-example',
                      dataLocation='Japan', domainName='alerts.example.com')
        params.update(values)
        reader = EmailExpression('[true()]', template.get('variables', {}))
        return {r['type'].split('/', 1)[1]: reader.resolve(r, params)
                for r in template_resources(template)
                if not r.get('existing') and reader.resolve(r.get('condition', True), params)}

    def test_only_prepare_defines_the_service_and_domain_once(self):
        for phase, template in [('prepare', self.prepare), ('link', self.link)]:
            with self.subTest(phase=phase):
                self.assertFalse(template.get('outputs'))
                for kind in ('emailServices', 'emailServices/domains'):
                    # ARM は existing 宣言も含め、条件評価の前に同じ ID の重複を拒否する。
                    definitions = [r for r in template_resources(template)
                                   if r['type'] == 'Microsoft.Communication/' + kind]
                    self.assertEqual(len(definitions), 1 if phase == 'prepare' else 0)

    def test_prepare_only_registers_the_customer_domain(self):
        resources = self.render(__references={})
        self.assertEqual(set(resources), {'emailServices', 'emailServices/domains'})
        domain = resources['emailServices/domains']
        self.assertEqual(domain['name'], 'email-example/alerts.example.com')
        self.assertEqual(domain['properties'], {'domainManagement': 'CustomerManaged',
                                                'userEngagementTracking': 'Disabled'})
        self.assertEqual(resources['emailServices']['properties']['dataLocation'], 'Japan')

    def test_link_rechecks_every_dns_record(self):
        for key in list(self.states):
            for state in (None, 'VerificationInProgress', 'VerificationFailed'):
                with self.subTest(key=key, state=state):
                    if state is None:
                        del self.states[key]
                    else:
                        self.states[key] = {'status': state}
                    with self.assertRaisesRegex(ValueError, 'Verify the domain'):
                        self.render(phase='link', __references=self.references)
                    self.states[key] = {'status': 'Verified'}

    def test_mismatched_region_or_domain_ownership_blocks_link(self):
        with self.assertRaises(ValueError):
            self.render(phase='link', dataLocation='Europe', __references=self.references)
        self.domain['domainManagement'] = 'AzureManaged'
        with self.assertRaises(ValueError):
            self.render(phase='link', __references=self.references)

    def test_link_uses_only_the_verified_domain_and_the_builtin_sender(self):
        resources = self.render(phase='link', __references=self.references)
        self.assertEqual(set(resources), {'communicationServices'})
        mail = resources['communicationServices']
        self.assertEqual(mail['name'], 'acs-example')
        self.assertEqual(mail['properties']['linkedDomains'],
                         [('Microsoft.Communication/emailServices/domains', 'email-example', 'alerts.example.com')])
        self.assertTrue(mail['properties']['disableLocalAuth'])
        self.assertEqual(self.link['parameters']['senderUsername']['defaultValue'], 'DoNotReply')

    def test_additional_sender_requires_successful_link(self):
        resources = self.render(phase='link', senderUsername='ops', __references=self.references)
        sender = resources['emailServices/domains/senderUsernames']
        self.assertEqual(sender['name'], 'email-example/alerts.example.com/ops')
        self.assertEqual(sender['properties']['username'], 'ops')
        self.assertEqual(sender['dependsOn'],
                         [('Microsoft.Communication/communicationServices', 'acs-example')])
