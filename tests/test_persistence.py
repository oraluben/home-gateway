import base64
import importlib.util
import hashlib
import io
import json
import pathlib
import sys
import tarfile
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import backup
import deploy

spec = importlib.util.spec_from_file_location('installer', ROOT / 'tools/guest-install.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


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
                backup.inspect_snapshot(snapshot({name: b'should-not-restore'}))

    def test_snapshot_keeps_selections_without_requiring_a_live_database(self):
        metadata, count = backup.inspect_snapshot(snapshot())
        self.assertEqual(metadata['selected'], {'AI': 'US-1'})
        self.assertEqual(count, 4)

    def test_snapshot_accepts_totp_file_and_rendered_secrets_have_restricted_permissions(self):
        _, count = backup.inspect_snapshot(snapshot({'config/secrets/vpn-token': b'test-token'}))
        self.assertEqual(count, 5)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            installer.write_vpn_secrets(root, {'vpn_token': 'test-token'})
            token = root / 'config/secrets/vpn-token'
            self.assertEqual(token.read_text(), 'test-token\n')
            self.assertEqual(token.stat().st_mode & 0o777, 0o600)
            self.assertEqual(token.parent.stat().st_mode & 0o777, 0o700)
            self.assertFalse((token.parent / 'vpn-password').exists())

    def test_snapshot_accepts_installed_policy_tree(self):
        _, count = backup.inspect_snapshot(snapshot({
            'config/policy/gateway-policy.yaml': b'rules: []',
            'config/policy/rules/AI.list': b'DOMAIN,example.com',
        }))
        self.assertEqual(count, 6)

    def test_source_archive_excludes_operator_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            required = ('versions.json', 'image/mihomo', 'artifacts/dashboard.tgz', 'tools/guest-install.py',
                        'tools/ssh_access.py', 'image/runtime.py')
            for name in required:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'public input')
            for name in ('config/gateway.yaml', 'config/secrets/vpn-token', '.env', 'data/subscription/current.yaml', 'access/id_ed25519',
                         'deployment.json', 'tools/authorized_keys'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'PRIVATE SENTINEL')
            with patch.object(deploy, 'ROOT', root):
                body = deploy.source_archive()
            with tarfile.open(fileobj=io.BytesIO(body)) as archive:
                self.assertEqual({entry.name for entry in archive.getmembers()}, set(required))
                self.assertTrue(all(b'PRIVATE SENTINEL' not in archive.extractfile(entry).read()
                                    for entry in archive.getmembers()))

    def test_materialize_uses_shared_profile_and_does_not_mutate_operator_config(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = pathlib.Path(directory) / 'profiles.json'
            profile.write_text(json.dumps({'vpn2': {'server': 'vpn.example.invalid', 'username': 'operator',
                                                   'credential': 'existing-vpn'}}))
            config = {'runtime': {'vpn': {'attempts': 1}, 'subscription': {}, 'mihomo': {}, 'network': {}},
                      'network': {'address': '192.168.50.201/24'},
                      'vpn_profiles_file': str(profile), 'vpn_profile': 'vpn2',
                      'secrets': {'subscription_url': 'sub', 'controller': 'panel'}}
            with patch.object(deploy, 'secret', side_effect=lambda entry: 'resolved-' + entry):
                bundle = deploy.materialize(config)
            self.assertEqual(bundle['vpn_password'], 'resolved-existing-vpn')
            self.assertEqual(bundle['runtime']['vpn']['server'], 'vpn.example.invalid')
            self.assertEqual(bundle['runtime']['vpn']['password_file'], 'secrets/vpn-password')
            self.assertEqual(config['runtime']['subscription'], {})
            self.assertEqual(bundle['runtime']['network']['address'], '192.168.50.201/24')
            self.assertEqual(config['runtime']['network'], {})

    def test_materialize_packages_policy_bundle_without_runtime_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            policy = root / 'policy'
            (policy / 'rules').mkdir(parents=True)
            (policy / 'gateway-policy.yaml').write_text('schema: 1\n')
            (policy / 'rules/internal.list').write_text('DOMAIN,example.com\n')
            profile = root / 'profiles.json'
            profile.write_text(json.dumps({'vpn2': {'server': 'vpn.example.invalid', 'username': 'operator',
                                                   'credential': 'existing-vpn'}}))
            config = {'runtime': {'vpn': {'attempts': 1}, 'subscription': {}, 'mihomo': {}, 'network': {},
                                  'policy': {'enabled': True, 'file': 'policy/gateway-policy.yaml', 'roles': {}}},
                      'policy_bundle': str(policy), 'network': {'address': '192.168.50.201/24'},
                      'vpn_profiles_file': str(profile), 'vpn_profile': 'vpn2',
                      'secrets': {'subscription_url': 'sub', 'controller': 'panel'}}
            with patch.object(deploy, 'secret', side_effect=lambda entry: 'resolved-' + entry):
                bundle = deploy.materialize(config)
            self.assertIn('policy_bundle', bundle)
            self.assertNotIn('policy_bundle', bundle['runtime'])
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(bundle['policy_bundle']))) as archive:
                self.assertEqual({entry.name for entry in archive.getmembers()},
                                 {'gateway-policy.yaml', 'rules/internal.list'})

    def test_guest_rejects_symlink_in_source_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            archive = root / 'source.tgz'
            with tarfile.open(archive, 'w:gz') as package:
                entry = tarfile.TarInfo('image/runtime.py')
                entry.type = tarfile.SYMTYPE
                entry.linkname = '/etc/shadow'
                package.addfile(entry)
            with self.assertRaises(ValueError):
                installer.safe_extract(archive, root / 'stage')

    def test_dashboard_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            archive = root / 'ui.tgz'
            with tarfile.open(archive, 'w:gz') as package:
                entry = tarfile.TarInfo('../outside')
                entry.size = 1
                package.addfile(entry, io.BytesIO(b'x'))
            with self.assertRaises(ValueError):
                installer.install_ui(archive, root / 'ui')
            self.assertFalse((root / 'outside').exists())

    def test_validate_only_stages_and_validates_without_touching_running_gateway(self):
        with tempfile.TemporaryDirectory() as directory:
            project = pathlib.Path(directory)
            (project / 'data/subscription').mkdir(parents=True)
            (project / 'data/subscription/current.yaml').write_text('proxies: []')
            versions = {'version': 'test',
                        'mihomo': {'binary_sha256': hashlib.sha256(b'binary').hexdigest()},
                        'dashboard': {'sha256': hashlib.sha256(b'ui').hexdigest()}}
            bundle = {'version': 'test', 'vpn_password': 'fake-test-value',
                      'runtime': {'network': {}, 'clash': {}, 'vpn': {},
                                  'subscription': {'enabled': False}, 'mihomo': {}}}

            def unpack(_, stage):
                for name, body in {'versions.json': json.dumps(versions).encode(),
                                   'image/mihomo': b'binary', 'image/vpn-hook.py': b'# hook\n',
                                   'image/diagnostics.py': b'# diagnostics\n',
                                   'artifacts/dashboard.tgz': b'ui'}.items():
                    path = stage / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(body)

            commands = []

            def execute(command, **_):
                commands.append(command)
                return b''

            with patch.object(installer, 'PROJECT', project), patch.object(installer, 'safe_extract', side_effect=unpack), \
                 patch.object(installer, 'run', side_effect=execute), \
                 patch.object(installer.importlib, 'import_module', return_value=types.SimpleNamespace(render_mihomo=lambda *_: {})), \
                 patch.object(installer, 'install_ui') as install_ui, \
                 patch.object(sys, 'argv', ['installer', '--source', 'fixture.tgz', '--validate-only']), \
                 patch.object(sys, 'stdin', io.StringIO(json.dumps(bundle))), patch.object(sys, 'stdout', io.StringIO()) as output:
                installer.main()
            self.assertTrue(json.loads(output.getvalue())['running_gateway_unchanged'])
            self.assertFalse(any(command[0] == 'systemctl' for command in commands))
            self.assertFalse(any('docker' in str(command) for command in commands))
            self.assertFalse((project / '.env').exists())
            self.assertFalse((project / 'config').exists())
            install_ui.assert_called_once()

    def test_policy_archive_packages_relative_policy_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'policy'
            (root / 'rules').mkdir(parents=True)
            (root / 'gateway-policy.yaml').write_text('schema: 1\n')
            (root / 'rules/internal.list').write_text('DOMAIN,example.com\n')
            config = {'policy_bundle': str(root),
                      'runtime': {'policy': {'enabled': True, 'file': 'policy/gateway-policy.yaml', 'roles': {}}}}
            body = deploy.policy_archive(config)
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(body))) as archive:
                self.assertEqual({entry.name for entry in archive.getmembers()},
                                 {'gateway-policy.yaml', 'rules/internal.list'})

    def test_policy_archive_rejects_incomplete_disabled_or_escaping_bundles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'policy'
            root.mkdir()
            base = {'policy_bundle': str(root),
                    'runtime': {'policy': {'enabled': True, 'file': 'policy/gateway-policy.yaml', 'roles': {}}}}
            with self.assertRaisesRegex(ValueError, 'does not contain'):
                deploy.policy_archive(base)
            (root / 'gateway-policy.yaml').write_text('schema: 1\n')
            outside = pathlib.Path(directory) / 'policy.yaml'
            outside.write_text('schema: 1\n')
            (root / 'linked').symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'regular files'):
                deploy.policy_archive(base)
            (root / 'linked').unlink()
            disabled = {'policy_bundle': str(root), 'runtime': {'policy': {'enabled': False, 'file': 'x'}}}
            with self.assertRaisesRegex(ValueError, 'requires'):
                deploy.policy_archive(disabled)


if __name__ == '__main__':
    unittest.main()
