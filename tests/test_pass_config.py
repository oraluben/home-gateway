import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import deploy


def configuration():
    return {
        'host': {'backend': 'linux'},
        'connection': {'Address': '192.168.1.201', 'User': 'gateway'},
        'network': {'address': '192.168.1.201/24', 'gateway': '192.168.1.1', 'dns': ['192.168.1.1']},
        'runtime': {'network': {'interface': 'lan0'}, 'vpn': {'interface': 'vpn0'},
                    'subscription': {},
                    'mihomo': {'external-controller': '0.0.0.0:9090', 'secret': 'PRIVATE-PANEL'}},
        'vpn_profiles_pass': 'vpn/profiles', 'vpn_profile': 'vpn2',
        'policy_dir': str(ROOT / 'tests/fixtures/policy'),
        'secrets': {'subscription_url': 'sub', 'controller': 'panel'},
    }


class PassConfigTests(unittest.TestCase):
    def test_default_pass_store_loads_and_ignores_legacy_connection_fields(self):
        with patch.dict(os.environ, {'HOME_GATEWAY_DEPLOYMENT': ''}), \
             patch.object(deploy, 'secret', return_value=json.dumps(configuration())) as read:
            config = deploy.load_deployment()
        read.assert_called_once_with('home-gateway/deployment')
        inputs = deploy.host_inputs(config)
        self.assertEqual(inputs['interface'], 'lan0')
        self.assertEqual(inputs['controller'], '0.0.0.0:9090')
        self.assertNotIn('PRIVATE-PANEL', json.dumps(inputs))

    def test_profile_and_password_are_resolved_from_pass_without_dotfiles(self):
        config = configuration()
        values = {'vpn/profiles': json.dumps({'vpn2': {'server': 'vpn.example.invalid',
                                                       'username': 'operator', 'credential': 'shared-vpn'}}),
                  'shared-vpn': 'VPN-VALUE', 'sub': 'SUB-VALUE', 'panel': 'PANEL-VALUE'}
        with patch.object(deploy, 'secret', side_effect=values.__getitem__):
            bundle = deploy.materialize(config)
        self.assertEqual(bundle['vpn_password'], 'VPN-VALUE')
        self.assertEqual(bundle['runtime']['vpn']['server'], 'vpn.example.invalid')
        self.assertNotIn('server', config['runtime']['vpn'])
        self.assertNotIn('vpn_profiles_pass', bundle)
        self.assertNotIn('connection', bundle)

    def test_invalid_json_does_not_include_decrypted_contents_in_error(self):
        with patch.object(deploy, 'secret', return_value='PRIVATE-CONTENTS malformed'), \
             self.assertRaises(ValueError) as error:
            deploy.load_deployment('pass:home-gateway/deployment')
        self.assertNotIn('PRIVATE-CONTENTS', str(error.exception))

    def test_run_prepare_validates_sudo_on_tty_before_piping_stdin(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, bool(kwargs.get('capture_output'))))
            if cmd == ['sudo', '-v']:
                return type('R', (), {'returncode': 0})()
            return type('R', (), {'returncode': 0, 'stdout': b'{"supported": true, "ready": true, "blockers": [], "changes": []}'})()

        with patch.object(deploy, 'load_deployment', return_value=configuration()), \
             patch('os.geteuid', return_value=1000), \
             patch('subprocess.run', side_effect=fake_run):
            report = deploy.run_prepare(ROOT)
        self.assertTrue(report['ready'])
        self.assertEqual(calls[0], (['sudo', '-v'], False))
        self.assertEqual(calls[1][0][:3], ['sudo', '-n', '/usr/bin/python3'])
        self.assertTrue(calls[1][1])


if __name__ == '__main__':
    unittest.main()
