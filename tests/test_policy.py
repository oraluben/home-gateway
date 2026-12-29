import copy
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import config as configuration


class GatewayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = pathlib.Path(self.temporary)
        self.config = {
            'network': {'interface': 'lan0'},
            'subscription': {'enabled': True, 'required_groups': ['AI', 'Main']},
            'mihomo': {'external-controller': '0.0.0.0:9090', 'secret': 'test-key',
                       'mode': 'rule', 'interface-name': 'lan0'},
            'policy': {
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
            'rules': [
                'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
                'RULE-SET,direct-exceptions,DIRECT',
                'RULE-SET,internal,internal-egress',
                'RULE-SET,ai,ai-egress',
                'GEOSITE,cn,DIRECT',
                'MATCH,general-egress',
            ],
            'rule-providers': {
                'direct-exceptions': {'type': 'inline', 'behavior': 'classical',
                                      'payload': ['DOMAIN-SUFFIX,example.com']},
                'internal': {'type': 'inline', 'behavior': 'classical',
                             'payload': ['DOMAIN-SUFFIX,internal.example']},
                'ai': {'type': 'inline', 'behavior': 'classical',
                       'payload': ['DOMAIN-SUFFIX,ai.example']},
            },
        }

    def render(self):
        return configuration.render_mihomo(self.config, self.subscription, policy=self.policy)

    def test_policy_owns_rules_and_omits_interface_name_for_local_vpn_reuse(self):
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
        self.assertEqual(result['external-controller'], '0.0.0.0:9090')
        self.assertEqual(result['secret'], 'test-key')
        self.assertEqual(result['tun'], {'enable': False})
        self.assertEqual(result['dns'], {'enable': False})
        self.assertFalse(result['ipv6'])
        self.assertFalse(result['allow-lan'])
        self.assertEqual(result['bind-address'], '127.0.0.1')
        self.assertEqual(result['mixed-port'], 7897)
        self.assertEqual(result['tproxy-port'], 7893)
        self.assertNotIn('interface-name', result)
        self.assertEqual(result['mode'], 'rule')
        self.assertTrue(result['profile']['store-selected'])

    def test_wildcard_or_lan_controller_requires_nonempty_secret(self):
        config = copy.deepcopy(self.config)
        config['mihomo']['secret'] = '  '
        with self.assertRaisesRegex(ValueError, 'access key'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)
        self.assertEqual(configuration.controller_connect_host('0.0.0.0'), '127.0.0.1')
        self.assertEqual(configuration.controller_connect_host('192.168.1.201'), '192.168.1.201')

    def test_policy_mode_does_not_require_subscription_rules(self):
        subscription = copy.deepcopy(self.subscription)
        del subscription['rules']
        result = configuration.render_mihomo(self.config, subscription, policy=self.policy)
        self.assertEqual(result['rules'], self.policy['rules'])

    def test_rule_targets_must_be_declared_in_the_role_mapping(self):
        config = copy.deepcopy(self.config)
        del config['policy']['roles']['ai-egress']
        with self.assertRaisesRegex(ValueError, 'undeclared role'):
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

    def test_fallback_role_filters_leaf_nodes_orders_preferred_first_and_rejects_empty(self):
        subscription = copy.deepcopy(self.subscription)
        subscription['proxies'] = [
            {'name': name, 'type': 'http', 'server': '127.0.0.1', 'port': 1234}
            for name in ('HK-1', 'US-1', 'US-2', 'US-Fast-AI')
        ]
        # Subscription group AI starts with HK-1; filtered fallback role must only pick matching leaf nodes
        subscription['proxy-groups'][0]['proxies'] = ['HK-1', 'US-1', 'US-Fast-AI']
        config = copy.deepcopy(self.config)
        config['policy']['roles']['ai-egress'] = {
            'type': 'fallback',
            'filter': r'^US-',
            'prefer': r'AI',
            'url': 'https://www.gstatic.com/generate_204',
            'interval': 120,
            'timeout': 5000,
        }
        rendered = configuration.render_mihomo(config, subscription, policy=self.policy)
        groups = {g['name']: g for g in rendered['proxy-groups']}
        self.assertEqual(groups['ai-egress']['type'], 'fallback')
        self.assertEqual(groups['ai-egress']['proxies'], ['US-Fast-AI', 'US-1', 'US-2'])
        self.assertFalse(groups['ai-egress']['lazy'])

        empty_cfg = copy.deepcopy(config)
        empty_cfg['policy']['roles']['ai-egress'] = {'type': 'fallback', 'filter': '^NO_MATCH$'}
        with self.assertRaisesRegex(ValueError, 'matched no subscription nodes'):
            configuration.render_mihomo(empty_cfg, subscription, policy=self.policy)

    def test_policy_mode_rejects_policy_owned_runtime_sections(self):
        config = copy.deepcopy(self.config)
        config['mihomo']['rules'] = ['MATCH,DIRECT']
        with self.assertRaisesRegex(ValueError, 'policy-owned fields'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)

    def test_fixed_policy_file_is_loaded_from_the_config_directory(self):
        (self.directory / 'policy').mkdir()
        (self.directory / 'policy/policy.yaml').write_text(yaml.safe_dump({
            'rules': ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'],
            'rule-providers': {'internal': {'type': 'inline', 'behavior': 'classical',
                                            'payload': ['DOMAIN-SUFFIX,internal.example']}},
        }))
        with patch.object(configuration, 'CONFIG', self.directory / 'gateway.yaml'):
            result = configuration.render_mihomo(self.config, self.subscription)
        self.assertEqual(result['rules'], ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'])
        self.assertEqual(result['rule-providers']['internal']['payload'], ['DOMAIN-SUFFIX,internal.example'])

    def test_missing_policy_file_is_an_error(self):
        with patch.object(configuration, 'CONFIG', self.directory / 'gateway.yaml'):
            with self.assertRaisesRegex(ValueError, 'missing'):
                configuration.render_mihomo(self.config, self.subscription)

    def test_fixed_policy_file_resolves_file_rule_providers(self):
        policy = self.directory / 'policy'
        (policy / 'rules').mkdir(parents=True)
        (policy / 'rules/internal.list').write_text('DOMAIN-SUFFIX,internal.example\n')
        (policy / 'policy.yaml').write_text(yaml.safe_dump({
            'rules': ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'],
            'rule-providers': {'internal': {'type': 'file', 'behavior': 'classical',
                                            'format': 'text', 'path': './rules/internal.list'}},
        }))
        with patch.object(configuration, 'CONFIG', self.directory / 'gateway.yaml'):
            result = configuration.render_mihomo(self.config, self.subscription)
        self.assertEqual(result['rule-providers']['internal']['path'],
                         str((policy / 'rules/internal.list').resolve()))

    def test_policy_requires_a_role_mapping(self):
        config = copy.deepcopy(self.config)
        del config['policy']
        with self.assertRaisesRegex(ValueError, 'Gateway policy settings'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)
        config = copy.deepcopy(self.config)
        config['policy'] = {}
        with self.assertRaisesRegex(ValueError, 'must map'):
            configuration.render_mihomo(config, self.subscription, policy=self.policy)

    def test_invalid_policy_shape_is_rejected(self):
        cases = [
            ({'rules': ['GEOSITE,cn,DIRECT']}, 'MATCH'),
            ({'rules': ['MATCH,general-egress', 'GEOSITE,cn,DIRECT',
                        'MATCH,general-egress']}, 'final'),
            ({'rules': ['GEOSITE,cn,unknown', 'MATCH,general-egress']}, 'undeclared role'),
            ({'rules': ['RULE-SET,missing,DIRECT', 'MATCH,general-egress']}, 'unknown rule provider'),
            ({'rules': ['MATCH,DIRECT'], 'rule-providers': {'internal': {'type': 'http', 'url': 'x'}}}, 'inline or file'),
            ({'rules': ['MATCH,DIRECT'], 'rule-providers': {'internal': {'type': 'inline'}}}, 'payload'),
            ({'rules': ['MATCH,DIRECT'], 'schema': 1}, 'Unsupported'),
        ]
        for policy, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                configuration.validate_policy(policy, self.config['policy']['roles'])

    def test_file_rule_providers_resolve_inside_the_policy_directory(self):
        (self.directory / 'rules').mkdir()
        (self.directory / 'rules/internal.list').write_text('DOMAIN-SUFFIX,internal.example\n')
        policy = {
            'rules': ['RULE-SET,internal,internal-egress', 'MATCH,general-egress'],
            'rule-providers': {'internal': {'type': 'file', 'behavior': 'classical',
                                            'format': 'text', 'path': './rules/internal.list'}},
        }
        result = configuration.validate_policy(policy, self.config['policy']['roles'], self.directory)
        self.assertEqual(result['rule-providers']['internal']['path'],
                         str((self.directory / 'rules/internal.list').resolve()))
        with self.assertRaisesRegex(ValueError, 'missing'):
            configuration.validate_policy({
                'rules': ['MATCH,DIRECT'],
                'rule-providers': {'internal': {'type': 'file', 'path': './rules/missing.list'}},
            }, self.config['policy']['roles'], self.directory)
        base = self.directory / 'policy'
        base.mkdir()
        (self.directory / 'outside.list').write_text('DOMAIN,example.com\n')
        with self.assertRaisesRegex(ValueError, 'escapes'):
            configuration.validate_policy({
                'rules': ['MATCH,DIRECT'],
                'rule-providers': {'internal': {'type': 'file', 'path': '../outside.list'}},
            }, self.config['policy']['roles'], base)


if __name__ == '__main__':
    unittest.main()
