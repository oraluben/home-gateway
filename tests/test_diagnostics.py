import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import config as _config
from gateway import deploy, diagnostics

loader = importlib.machinery.SourceFileLoader('gatewayctl_cli', str(ROOT / 'gatewayctl'))
spec = importlib.util.spec_from_loader('gatewayctl_cli', loader)
gatewayctl = importlib.util.module_from_spec(spec)
loader.exec_module(gatewayctl)


def healthy_status():
    return {'version': 'test', 'controller': {'vpn_connected': True, 'transparent_proxy': True,
            'components': {'vpn': {'state': 'running', 'attempts': 2, 'max_attempts': 4, 'retry_in_seconds': None}}},
            'supervisor_status_fresh': True, 'proxy_routing': {'ready': True},
            'proxy_rules_present': True, 'base_rules_present': True, 'forwarding_enabled': True,
            'source_validation': {'ready': True},
            'dns_policy': {'vpn_dns_active': True, 'error': None}, 'subscription': {}}


class DiagnosticsTests(unittest.TestCase):
    def test_status_reads_tmpfs_run_and_never_emits_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            run_dir = root / 'run'
            data_dir = root / 'data'
            run_dir.mkdir()
            data_dir.mkdir()
            (run_dir / 'status.json').write_text(json.dumps(healthy_status()['controller']))
            (data_dir / 'deployment.json').write_text(json.dumps({'version': 'test', 'private_field': 'PRIVATE-CONTENT'}))
            (data_dir / 'subscription-status.json').write_text(
                json.dumps({'state': 'success', 'url': 'PRIVATE-URL', 'secret': 'PRIVATE-CONTENT'})
            )
            config = {'network': {'interface': 'lan0'}, 'mihomo': {'secret': 'PRIVATE-CONTENT'},
                      'vpn': {'username': 'PRIVATE-USER'}, 'subscription': {'url': 'PRIVATE-URL'}}
            read_text = pathlib.Path.read_text

            def read(path, *args, **kwargs):
                if str(path) == '/proc/sys/net/ipv4/ip_forward':
                    return '1\n'
                return '0\n' if str(path).endswith('/src_valid_mark') else read_text(path, *args, **kwargs)

            with patch.object(_config, 'RUN', run_dir), patch.object(_config, 'DATA', data_dir), \
                 patch.object(_config, 'load_config', return_value=config), \
                 patch.object(diagnostics, 'proxy_routing_status', return_value={'ready': True}), \
                 patch.object(diagnostics, 'command', return_value=types.SimpleNamespace(returncode=0, stdout='[]')), \
                 patch.object(pathlib.Path, 'read_text', read):
                value = diagnostics.status()
                self.assertTrue(value['supervisor_status_fresh'])
                for secret in ('PRIVATE-CONTENT', 'PRIVATE-URL', 'PRIVATE-USER'):
                    self.assertNotIn(secret, json.dumps(value))
                os.utime(run_dir / 'status.json', (0, 0))
                self.assertFalse(diagnostics.status()['supervisor_status_fresh'])

    def test_unhealthy_vpn_dns_or_routing_produces_nonzero_status(self):
        cases = [('vpn', {'controller': {'vpn_connected': False, 'components': {'vpn': {}}}}),
                 ('DNS', {'dns_policy': {'vpn_dns_active': False}}),
                 ('supervisor', {'supervisor_status_fresh': False}),
                 ('base', {'base_rules_present': False}),
                 ('proxy', {'controller': {'transparent_proxy': True, 'components': {'clash': {}}},
                            'proxy_routing': {'ready': False}}),
                 ('source-validation', {'controller': {'transparent_proxy': True, 'components': {'clash': {}}},
                                        'source_validation': {'ready': False}})]
        for name, overrides in cases:
            with self.subTest(name=name), \
                 patch.object(diagnostics, 'status', return_value={**healthy_status(), **overrides}), \
                 patch('sys.stdout', io.StringIO()):
                self.assertEqual(diagnostics.run_status_or_check('status', as_json=True), 1)

    def test_check_distinguishes_protected_site_from_network_failure(self):
        for code, expected in (('200', True), ('204', True), ('401', True), ('403', True), ('000', False), ('503', False)):
            with self.subTest(code=code), patch.object(diagnostics.subprocess, 'run',
                    return_value=types.SimpleNamespace(returncode=0, stdout=code, stderr='PRIVATE-URL')):
                result = diagnostics.http_check('corporate_web', 'https://private.invalid/path')
                self.assertEqual(result['reachable'], expected)
                self.assertNotIn('private.invalid', json.dumps(result))
        with patch.object(diagnostics.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['curl'], 15)):
            self.assertFalse(diagnostics.http_check('corporate_web', 'https://private.invalid')['reachable'])

    def test_proxy_check_uses_the_mixed_proxy_and_ignores_inherited_bypass(self):
        with patch.object(diagnostics.subprocess, 'run',
                          return_value=types.SimpleNamespace(returncode=0, stdout='204')) as run:
            self.assertTrue(diagnostics.http_check('proxy_web', 'https://example.invalid', True)['reachable'])
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--proxy') + 1], 'http://127.0.0.1:7897')
        self.assertEqual(command[command.index('--noproxy') + 1], '')

    def test_ctl_writes_trigger_files_to_run_tmpfs_and_tails_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            run_dir, data_dir = root / 'run', root / 'data'
            (data_dir / 'logs').mkdir(parents=True)
            (data_dir / 'logs/vpn.log').write_text('first\nsecond\nthird\n')
            with patch.object(_config, 'RUN', run_dir), patch.object(_config, 'DATA', data_dir), \
                 patch('sys.stdout', io.StringIO()):
                self.assertEqual(diagnostics.run_ctl('retry', 'vpn'), 0)
                self.assertEqual({item.name for item in run_dir.iterdir()}, {'retry-vpn'})
            output = io.StringIO()
            with patch.object(_config, 'DATA', data_dir), patch('sys.stdout', output):
                self.assertEqual(diagnostics.run_ctl('logs', 'vpn', lines=2), 0)
            self.assertEqual(output.getvalue(), 'second\nthird\n')

    def test_user_commands_refuse_direct_sudo_to_protect_user_pass_store(self):
        with patch.object(deploy.os, 'geteuid', return_value=0):
            for fn in (lambda: deploy.run_prepare(ROOT),
                       lambda: deploy.run_deploy(ROOT),
                       lambda: deploy.run_backup(ROOT)):
                with self.assertRaisesRegex(RuntimeError, 'normal user'):
                    fn()

    def test_thin_cli_defaults_to_status_and_routes_ctl(self):
        with patch.object(gatewayctl.os, 'geteuid', return_value=0), \
             patch.object(diagnostics, 'run_status_or_check', return_value=0) as st, \
             patch.object(diagnostics, 'run_ctl', return_value=0) as ctl:
            self.assertEqual(gatewayctl.main(['--json']), 0)
            st.assert_called_once_with('status', as_json=True, corporate_url=None)
            self.assertEqual(gatewayctl.main(['ctl', 'retry', 'clash']), 0)
            ctl.assert_called_once_with('retry', 'clash', lines=60)


if __name__ == '__main__':
    unittest.main()
