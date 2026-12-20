import copy
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'image'))
import configuration


class GatewayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = pathlib.Path(self.temporary)
        self.config = {
            'network': {'interface': 'eth0'},
            'subscription': {'enabled': True, 'required_groups': ['AI', 'Main']},
            'mihomo': {'external-controller': '192.168.1.201:9090', 'secret': 'test-key', 'mode': 'rule'},
            'policy': {
                'enabled': True,
                'file': 'policy.yaml',
                'roles': {'internal-egress': 'DIRECT', 'ai-egress': 'AI', 'general-egress': 'Main'},
            },
        }
        self.subscription = {
            'proxies': [{'name': name, 'type': 'http', 'server': '127.0.0.1', 'port': 1234}
                        for name in ('US-1', 'HK-1')],
            'proxy-groups': [
                {'name': 'AI', 'type': 'select', 'proxies': ['US-1']},
                {'name': 'Main', 'type': 'select', 'proxies': ['HK-1']},
            ],
            'rules': ['MATCH,Main'],
            'rule-providers': {'subscription-only': {
                'type': 'file', 'behavior': 'classical', 'format': 'text',
                'path': '/subscription/rules/subscription-only.list'}},
        }
        self.policy = {
            'schema': 1,
            'roles': ['internal-egress', 'ai-egress', 'general-egress'],
            'rules': [
                'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
                'RULE-SET,direct-exceptions,DIRECT',
                'RULE-SET,internal,internal-egress',
                'RULE-SET,ai,ai-egress',
                'GEOSITE,cn,DIRECT',
                'MATCH,general-egress',
            ],
            'rule-providers': {
                'direct-exceptions': {'type': 'file', 'behavior': 'classical', 'format': 'text',
                                      'path': '/config/policy/rules/direct-exceptions.list'},
                'internal': {'type': 'file', 'behavior': 'classical', 'format': 'text',
                             'path': '/config/policy/rules/internal.list'},
                'ai': {'type': 'file', 'behavior': 'classical', 'format': 'text',
                       'path': '/config/policy/rules/ai.list'},
            },
            'metadata': {'profile': 'gateway'},
        }

    def render(self):
        return configuration.render_mihomo(self.config, self.subscription, policy=self.policy)

    def test_policy_owns_rules_and_role_groups_while_subscription_supplies_nodes(self):
        result = self.render()
        self.assertEqual(result['rules'], self.policy['rules'])
        self.assertNotIn('subscription-only', result.get('rule-providers', {}))
        self.assertEqual(set(result['rule-providers']), set(self.policy['rule-providers']))
        groups = {group['name']: group for group in result['proxy-groups']}
        self.assertEqual(set(groups), {'AI', 'Main', 'internal-egress', 'ai-egress', 'general-egress'})
        self.assertEqual(groups['internal-egress'], {'name': 'internal-egress', 'type': 'select',
                                                    'proxies': ['DIRECT']})
        self.assertEqual(groups['ai-egress']['proxies'], ['AI'])
        self.assertEqual(groups['general-egress']['proxies'], ['Main'])
        self.assertEqual([proxy['name'] for proxy in result['proxies']], ['US-1', 'HK-1'])
        self.assertEqual(result['external-controller'], '192.168.1.201:9090')
        self.assertEqual(result['secret'], 'test-key')
        self.assertEqual(result['tun'], {'enable': False})
        self.assertEqual(result['dns'], {'enable': False})
        self.assertFalse(result['ipv6'])
        self.assertFalse(result['allow-lan'])
        self.assertEqual(result['bind-address'], '127.0.0.1')
        self.assertEqual(result['mixed-port'], 7897)
        self.assertEqual(result['tproxy-port'], 7893)
        self.assertEqual(result['interface-name'], 'eth0')
        self.assertEqual(result['mode'], 'rule')
        self.assertTrue(result['profile']['store-selected'])

    def test_policy_mode_does_not_require_subscription_rules(self):
        subscription = copy.deepcopy(self.subscription)
        del subscription['rules']
        result = configuration.render_mihomo(self.config, subscription, policy=self.policy)
        self.assertEqual(result['rules'], self.policy['rules'])

    def test_legacy_mode_keeps_subscription_rules_and_groups(self):
        config = copy.deepcopy(self.config)
        del config['policy']
        result = configuration.render_mihomo(config, self.subscription)
        self.assertEqual(result['rules'], ['MATCH,Main'])
        self.assertEqual(result['rule-providers'], self.subscription['rule-providers'])
        self.assertNotIn('internal-egress', {group['name'] for group in result['proxy-groups']})

    def test_every_declared_role_must_map_to_a_gateway_entry(self):
        config = copy.deepcopy(self.config)
        del config['policy']['roles']['ai-egress']
        with self.assertRaisesRegex(ValueError, 'not mapped'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)

    def test_unknown_or_conflicting_role_targets_are_rejected(self):
        config = copy.deepcopy(self.config)
        config['policy']['roles']['general-egress'] = 'missing'
        with self.assertRaisesRegex(ValueError, 'unknown subscription entry'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)

        subscription = copy.deepcopy(self.subscription)
        subscription['proxy-groups'].append({'name': 'general-egress', 'type': 'select', 'proxies': ['HK-1']})
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            configuration.render_mihomo(self.config, subscription, policy=self.policy)

    def test_policy_mode_rejects_policy_owned_runtime_sections(self):
        config = copy.deepcopy(self.config)
        config['mihomo']['rules'] = ['MATCH,DIRECT']
        with self.assertRaisesRegex(ValueError, 'policy-owned fields'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)

    def test_policy_file_is_loaded_from_the_config_directory(self):
        (self.directory / 'rules').mkdir()
        (self.directory / 'policy.yaml').write_text(yaml.safe_dump({
            'schema': 1,
            'roles': self.policy['roles'],
            'rules': ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'],
            'rule-providers': {'internal': {
                'type': 'file', 'behavior': 'classical', 'format': 'text',
                'path': 'rules/internal.list'}},
        }))
        with patch.object(configuration, 'CONFIG', self.directory / 'gateway.yaml'):
            result = configuration.render_mihomo(self.config, self.subscription)
        provider = result['rule-providers']['internal']
        self.assertEqual(provider['path'], str((self.directory / 'rules/internal.list').resolve()))
        self.assertEqual(result['rules'], ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'])

    def test_missing_policy_file_is_an_error(self):
        with patch.object(configuration, 'CONFIG', self.directory / 'gateway.yaml'):
            with self.assertRaisesRegex(ValueError, 'missing'):
                configuration.render_mihomo(self.config, self.subscription)

    def test_invalid_policy_shape_is_rejected(self):
        cases = [
            ({**self.policy, 'schema': 2}, 'schema'),
            ({**self.policy, 'rules': ['GEOSITE,cn,DIRECT']}, 'MATCH'),
            ({**self.policy, 'rules': ['MATCH,general-egress', 'GEOSITE,cn,DIRECT',
                                       'MATCH,general-egress']}, 'final'),
            ({**self.policy, 'rules': ['GEOSITE,cn,unknown', 'MATCH,general-egress']}, 'undeclared role'),
            ({**self.policy, 'rules': ['RULE-SET,missing,DIRECT', 'MATCH,general-egress']}, 'unknown rule provider'),
            ({**self.policy, 'rule-providers': {
                **self.policy['rule-providers'],
                'internal': {'type': 'file', 'path': 'relative.list'}}}, 'Relative'),
            ({**self.policy, 'roles': ['internal-egress', 'internal-egress']}, 'unique'),
            ({**self.policy, 'proxies': []}, 'Unsupported'),
        ]
        for policy, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                configuration.validate_policy(policy)


if __name__ == '__main__':
    unittest.main()
