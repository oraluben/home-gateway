import base64
import hashlib
import io
import json
import pathlib
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import deploy


def snapshot(extra=None):
    stream = io.BytesIO()
    entries = {'snapshot.json': json.dumps({'format': 1, 'selected': {'AI': 'US-1'}}).encode(),
               'versions.json': b'{}', 'config/gateway.yaml': b'private',
               'data/subscription/current.yaml': b'cached'}
    if extra:
        entries.update(extra)
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for name, body in entries.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            archive.addfile(entry, io.BytesIO(body))
    return stream.getvalue()


class PersistenceTests(unittest.TestCase):
    def test_restore_rejects_traversal_and_unexpected_credentials(self):
        for name in ('../outside', '/etc/shadow', 'config/other-secret', 'data/logs/vpn.log'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                deploy.inspect_snapshot(snapshot({name: b'should-not-restore'}))

    def test_snapshot_keeps_selections_without_requiring_a_live_database(self):
        metadata, count = deploy.inspect_snapshot(snapshot())
        self.assertEqual(metadata['selected'], {'AI': 'US-1'})
        self.assertEqual(count, 4)

    def test_snapshot_accepts_totp_file_and_rendered_secrets_have_restricted_permissions(self):
        _, count = deploy.inspect_snapshot(snapshot({'config/secrets/vpn-token': b'test-token'}))
        self.assertEqual(count, 5)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            deploy.write_vpn_secrets(root, {'vpn_token': 'test-token'})
            token = root / 'config/secrets/vpn-token'
            self.assertEqual(token.read_text(), 'test-token\n')
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)
            self.assertEqual(token.parent.stat().st_mode & 0o777, 0o700)
            self.assertFalse((token.parent / 'vpn-password').exists())

    def test_snapshot_accepts_the_installed_policy_tree(self):
        _, count = deploy.inspect_snapshot(snapshot({
            'config/policy/policy.yaml': b'rules: []',
            'config/policy/rules/ai.list': b'DOMAIN,example.com\n',
        }))
        self.assertEqual(count, 6)

    def test_materialize_uses_shared_profile_and_does_not_mutate_operator_config(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = pathlib.Path(directory) / 'profiles.json'
            profile.write_text(json.dumps({'vpn2': {'server': 'vpn.example.invalid', 'username': 'operator',
                                                    'credential': 'existing-vpn'}}))
            policy = pathlib.Path(directory) / 'policy'
            policy.mkdir()
            (policy / 'policy.yaml').write_text('rules:\n  - MATCH,DIRECT\n')
            config = {'runtime': {'vpn': {'attempts': 1}, 'subscription': {}, 'mihomo': {}, 'network': {}},
                      'network': {'address': '192.168.1.201/24'},
                      'vpn_profiles_file': str(profile), 'vpn_profile': 'vpn2',
                      'policy_dir': str(policy),
                      'secrets': {'subscription_url': 'sub', 'controller': 'panel'}}
            with patch.object(deploy, 'secret', side_effect=lambda entry: 'resolved-' + entry):
                bundle = deploy.materialize(config)
            self.assertEqual(bundle['vpn_password'], 'resolved-existing-vpn')
            self.assertEqual(bundle['runtime']['vpn']['server'], 'vpn.example.invalid')
            self.assertEqual(bundle['runtime']['vpn']['password_file'], 'secrets/vpn-password')
            self.assertEqual(config['runtime']['subscription'], {})
            self.assertEqual(bundle['runtime']['network']['address'], '192.168.1.201/24')
            self.assertEqual(config['runtime']['network'], {})
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(bundle['policy_dir']))) as archive:
                self.assertEqual({entry.name for entry in archive.getmembers()}, {'policy.yaml'})

    def test_materialize_requires_a_policy_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = pathlib.Path(directory) / 'profiles.json'
            profile.write_text(json.dumps({'vpn2': {'server': 'vpn.example.invalid', 'username': 'operator',
                                                    'credential': 'existing-vpn'}}))
            config = {'runtime': {'vpn': {}, 'subscription': {}, 'mihomo': {}, 'network': {}},
                      'vpn_profiles_file': str(profile), 'vpn_profile': 'vpn2',
                      'secrets': {'subscription_url': 'sub', 'controller': 'panel'}}
            with patch.object(deploy, 'secret', side_effect=lambda entry: 'resolved-' + entry), \
                    self.assertRaisesRegex(ValueError, 'policy_dir'):
                deploy.materialize(config)

    def test_policy_archive_keeps_files_and_rejects_symlinked_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'policy'
            (root / 'rules').mkdir(parents=True)
            (root / 'policy.yaml').write_text('rules: []\n')
            (root / 'rules/ai.list').write_text('DOMAIN,example.com\n')
            body = deploy.policy_archive(str(root))
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(body))) as archive:
                self.assertEqual({entry.name for entry in archive.getmembers()},
                                 {'policy.yaml', 'rules/ai.list'})
            (root / 'linked').symlink_to(root / 'rules')
            with self.assertRaisesRegex(ValueError, 'symlinked directories'):
                deploy.policy_archive(str(root))

    def test_safe_extract_rejects_symlinks_and_dashboard_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            archive = root / 'source.tgz'
            with tarfile.open(archive, 'w:gz') as package:
                entry = tarfile.TarInfo('policy.yaml')
                entry.type = tarfile.SYMTYPE
                entry.linkname = '/etc/shadow'
                package.addfile(entry)
            with self.assertRaises(ValueError):
                deploy.safe_extract(archive, root / 'stage')

            ui_archive = root / 'ui.tgz'
            with tarfile.open(ui_archive, 'w:gz') as package:
                entry = tarfile.TarInfo('../outside')
                entry.size = 1
                package.addfile(entry, io.BytesIO(b'x'))
            with self.assertRaises(ValueError):
                deploy.install_ui(ui_archive, root / 'ui')
            self.assertFalse((root / 'outside').exists())

    def test_validate_only_seeds_offline_geodata_and_leaves_running_gateway_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            fake_repo = base / 'repo'
            (fake_repo / 'gateway').mkdir(parents=True)
            for path in (ROOT / 'gateway').glob('*.py'):
                (fake_repo / 'gateway' / path.name).write_bytes(path.read_bytes())
            (fake_repo / 'gatewayctl').write_bytes((ROOT / 'gatewayctl').read_bytes())
            versions = {'version': '1.0.0',
                        'mihomo': {'binary_sha256': hashlib.sha256(b'mihomo-bin').hexdigest()},
                        'dashboard': {'sha256': hashlib.sha256(b'ui-tgz').hexdigest()}}
            (fake_repo / 'versions.json').write_text(json.dumps(versions))
            (fake_repo / 'artifacts').mkdir()
            (fake_repo / 'artifacts/mihomo').write_bytes(b'mihomo-bin')
            (fake_repo / 'artifacts/dashboard.tgz').write_bytes(b'ui-tgz')
            (fake_repo / 'artifacts/geosite.dat').write_bytes(b'geosite-offline')
            (fake_repo / 'artifacts/Country.mmdb').write_bytes(b'mmdb-offline')

            project = base / 'opt-home-gateway'
            bundle = {
                'version': '1.0.0',
                'vpn_password': 'secret-password',
                'policy_dir': deploy.policy_archive(str(ROOT / 'tests/fixtures/policy')),
                'runtime': {
                    'network': {'interface': 'lan0'},
                    'clash': {'enabled': True},
                    'vpn': {'enabled': True, 'interface': 'vpn0', 'server': 'vpn.invalid',
                            'username': 'user', 'password_file': 'secrets/vpn-password'},
                    'subscription': {'enabled': False},
                    'mihomo': {'external-controller': '0.0.0.0:9090', 'secret': 'panel-secret'},
                    'policy': {'roles': {'internal-egress': 'DIRECT',
                                         'ai-egress': 'DIRECT',
                                         'general-egress': 'DIRECT'}},
                },
            }
            commands = []

            def check_cmd(cmd, _proj, **kwargs):
                commands.append(cmd)
                self.assertTrue(kwargs.get('env', {}).get('SAFE_PATHS', '').endswith('/config/policy'))
                mihomo_dir = pathlib.Path(cmd[cmd.index('-d') + 1])
                self.assertEqual((mihomo_dir / 'geosite.dat').read_bytes(), b'geosite-offline')
                self.assertEqual((mihomo_dir / 'Country.mmdb').read_bytes(), b'mmdb-offline')
                return b''

            with patch.object(deploy, '_run_checked', side_effect=check_cmd), \
                 patch.object(deploy, 'install_ui') as install_ui, \
                 patch('sys.stdout', io.StringIO()) as out:
                result = deploy.root_apply(fake_repo, bundle, validate_only=True, project=project)
            self.assertTrue(result['running_gateway_unchanged'])
            self.assertTrue(json.loads(out.getvalue())['running_gateway_unchanged'])
            self.assertEqual(len(commands), 1)
            self.assertFalse(any(cmd[0] == 'systemctl' for cmd in commands))
            self.assertFalse((project / 'config').exists())
            install_ui.assert_called_once()

    def test_deploy_script_runs_standalone_without_package_context(self):
        import subprocess
        res = subprocess.run([sys.executable, str(ROOT / 'gateway/deploy.py'), '--help'],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        probe = subprocess.run([sys.executable, '-c',
                                'import deploy; assert callable(deploy._sub.download)'],
                               cwd=str(ROOT / 'gateway'), capture_output=True, text=True)
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_policy_or_role_only_change_hot_reloads_mihomo_without_stopping_gateway(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            fake_repo = base / 'repo'
            (fake_repo / 'gateway').mkdir(parents=True)
            for path in (ROOT / 'gateway').glob('*.py'):
                (fake_repo / 'gateway' / path.name).write_bytes(path.read_bytes())
            (fake_repo / 'gatewayctl').write_bytes((ROOT / 'gatewayctl').read_bytes())
            versions = {'version': '1.0.0',
                        'mihomo': {'binary_sha256': hashlib.sha256(b'mihomo-bin').hexdigest()},
                        'dashboard': {'sha256': hashlib.sha256(b'ui-tgz').hexdigest()}}
            (fake_repo / 'versions.json').write_text(json.dumps(versions))
            (fake_repo / 'artifacts').mkdir()
            (fake_repo / 'artifacts/mihomo').write_bytes(b'mihomo-bin')
            (fake_repo / 'artifacts/dashboard.tgz').write_bytes(b'ui-tgz')

            project = base / 'opt-home-gateway'
            project.mkdir(parents=True)
            # Pre-populate installed gateway matching code/binaries/secrets/vpn/network
            deploy.stage_from_repo(fake_repo, project)
            runtime_cfg = {
                'network': {'interface': 'lan0'},
                'clash': {'enabled': True},
                'vpn': {'enabled': True, 'interface': 'vpn0', 'server': 'vpn.invalid',
                        'username': 'user', 'password_file': 'secrets/vpn-password'},
                'subscription': {'enabled': False},
                'mihomo': {'external-controller': '0.0.0.0:9090', 'secret': 'panel-secret'},
                'policy': {'roles': {'internal-egress': 'DIRECT',
                                     'ai-egress': 'DIRECT',
                                     'general-egress': 'DIRECT'}},
            }
            deploy.write_vpn_secrets(project, {'vpn_password': 'secret-password'})
            deploy.write_private(project / 'config/gateway.yaml', yaml.safe_dump(runtime_cfg).encode())
            deploy.write_private(project / 'data/mihomo/generated.yaml', b'mode: rule\n')

            # Candidate changes policy rules without changing code, VPN, or network
            new_policy_dir = base / 'new-policy'
            (new_policy_dir / 'rules').mkdir(parents=True)
            (new_policy_dir / 'rules/ai.list').write_text('DOMAIN-SUFFIX,turns.goog\n')
            (new_policy_dir / 'policy.yaml').write_text(yaml.safe_dump({
                'rule-providers': {'ai': {'type': 'file', 'behavior': 'classical',
                                          'format': 'text', 'path': './rules/ai.list'}},
                'rules': ['RULE-SET,ai,ai-egress', 'MATCH,general-egress'],
            }))
            bundle = {
                'version': '1.0.0',
                'vpn_password': 'secret-password',
                'policy_dir': deploy.policy_archive(str(new_policy_dir)),
                'runtime': runtime_cfg,
            }
            api_calls = []

            def fake_api(_cfg, path, method='GET', payload=None):
                api_calls.append((method, path, payload))
                if path == '/configs' and method == 'GET':
                    return {'mode': 'rule'}
                if path == '/proxies':
                    return {'proxies': {}}
                return None

            def fake_subproc(cmd, **kwargs):
                if cmd[:3] == ['systemctl', 'is-active', '--quiet']:
                    return type('R', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()
                raise AssertionError(f'unexpected subprocess call during hot-reload: {cmd}')

            with patch.object(deploy, '_run_checked', return_value=b''), \
                 patch.object(deploy, 'install_ui'), \
                 patch.object(deploy._sub, 'api', side_effect=fake_api), \
                 patch.object(deploy.subprocess, 'run', side_effect=fake_subproc), \
                 patch('sys.stdout', io.StringIO()):
                receipt = deploy.root_apply(fake_repo, bundle, project=project)
            self.assertEqual(receipt['mode'], 'hot-reload')
            self.assertTrue(any(m == 'PUT' and p == '/configs?force=true' for m, p, _ in api_calls))
            self.assertIn('turns.goog', (project / 'config/policy/rules/ai.list').read_text())

    def test_hardlink_reuse_skips_ui_reextraction_preserves_backup_immutability_and_prunes(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            fake_repo = base / 'repo'
            (fake_repo / 'gateway').mkdir(parents=True)
            for path in (ROOT / 'gateway').glob('*.py'):
                (fake_repo / 'gateway' / path.name).write_bytes(path.read_bytes())
            (fake_repo / 'gatewayctl').write_bytes((ROOT / 'gatewayctl').read_bytes())
            versions = {'version': '1.0.0',
                        'mihomo': {'binary_sha256': hashlib.sha256(b'mihomo-bin').hexdigest()},
                        'dashboard': {'sha256': hashlib.sha256(b'ui-tgz').hexdigest()}}
            (fake_repo / 'versions.json').write_text(json.dumps(versions))
            (fake_repo / 'artifacts').mkdir()
            (fake_repo / 'artifacts/mihomo').write_bytes(b'mihomo-bin')
            (fake_repo / 'artifacts/dashboard.tgz').write_bytes(b'ui-tgz')

            project = base / 'opt-home-gateway'
            project.mkdir(parents=True)
            deploy.stage_from_repo(fake_repo, project)
            (project / 'data/mihomo/ui').mkdir(parents=True)
            (project / 'data/mihomo/ui/index.html').write_text('<html>cached-ui</html>')
            for idx in range(6):
                (project / f'data/backups/deploy-20260101-00000{idx}').mkdir(parents=True)

            runtime_cfg = {
                'network': {'interface': 'lan0'},
                'clash': {'enabled': True},
                'vpn': {'enabled': True, 'interface': 'vpn0', 'server': 'vpn.invalid',
                        'username': 'user', 'password_file': 'secrets/vpn-password'},
                'subscription': {'enabled': False},
                'mihomo': {'external-controller': '0.0.0.0:9090', 'secret': 'panel-secret'},
                'policy': {'roles': {'internal-egress': 'DIRECT',
                                     'ai-egress': 'DIRECT',
                                     'general-egress': 'DIRECT'}},
            }
            deploy.write_vpn_secrets(project, {'vpn_password': 'secret-password'})
            deploy.write_private(project / 'config/gateway.yaml', b'old-gateway-config\n')
            deploy.write_private(project / 'data/mihomo/generated.yaml', b'mode: rule\n')
            orig_mihomo_ino = (project / 'bin/mihomo').stat().st_ino
            orig_ui_ino = (project / 'data/mihomo/ui/index.html').stat().st_ino

            bundle = {
                'version': '1.0.0',
                'vpn_password': 'secret-password',
                'policy_dir': deploy.policy_archive(str(ROOT / 'tests/fixtures/policy')),
                'runtime': runtime_cfg,
            }

            def fake_subproc(cmd, **kwargs):
                if cmd[:3] == ['systemctl', 'is-active', '--quiet']:
                    return type('R', (), {'returncode': 0, 'stdout': b'', 'stderr': b''})()
                raise AssertionError(f'unexpected subprocess: {cmd}')

            with patch.object(deploy, '_run_checked', return_value=b''), \
                 patch.object(deploy, 'install_ui') as install_ui, \
                 patch.object(deploy._sub, 'api', return_value={'mode': 'rule', 'proxies': {}}), \
                 patch('sys.stdout', io.StringIO()):
                with patch.object(deploy.subprocess, 'run', side_effect=fake_subproc):
                    # Update gateway.yaml beforehand so _can_hot_reload passes cleanly
                    deploy.write_private(project / 'config/gateway.yaml', yaml.safe_dump(runtime_cfg).encode())
                    receipt = deploy.root_apply(fake_repo, bundle, project=project)

            # UI archive was NOT re-extracted because versions.json dashboard sha256 matched
            install_ui.assert_not_called()
            backup_dir = pathlib.Path(receipt['backup'])
            # Binary and UI in backup share hardlink inodes (zero-copy)
            self.assertEqual((backup_dir / 'bin/mihomo').stat().st_ino, orig_mihomo_ino)
            self.assertEqual((backup_dir / 'ui/index.html').stat().st_ino, orig_ui_ino)
            # write_private copy-on-write guarantees mutating config/gateway.yaml never mutates backup
            deploy.write_private(project / 'config/gateway.yaml', b'mutated-later\n')
            self.assertNotEqual((backup_dir / 'config/gateway.yaml').read_bytes(), b'mutated-later\n')
            # Old backups pruned to MAX_BACKUPS (5)
            remaining = [p.name for p in (project / 'data/backups').iterdir() if p.is_dir()]
            self.assertEqual(len(remaining), deploy.MAX_BACKUPS)


if __name__ == '__main__':
    unittest.main()
