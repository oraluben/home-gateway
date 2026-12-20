"""Root-side transaction: stage native gateway code/configuration, validate, then switch."""
import argparse
import base64
import datetime
import hashlib
import importlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import yaml

PROJECT = pathlib.Path('/opt/home-gateway')
PHASE = 'unpack'


def run(command, **kwargs):
    result = subprocess.run(command, capture_output=True, timeout=kwargs.pop('timeout', 40), **kwargs)
    if result.returncode:
        write(PROJECT / 'data/deployment-error.log', json.dumps({
            'phase': PHASE, 'command': command[0], 'exit': result.returncode,
            'stdout': result.stdout.decode(errors='replace')[-8192:],
            'stderr': result.stderr.decode(errors='replace')[-8192:]}).encode())
        raise RuntimeError('Operation failed: ' + command[0])
    return result.stdout


def write(path, body, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_bytes(body)
    path.chmod(mode)


def private_tree(path):
    path = pathlib.Path(path)
    if not path.exists():
        return
    for root, directories, files in os.walk(path):
        os.chmod(root, 0o700)
        for name in files:
            os.chmod(os.path.join(root, name), 0o600)


def write_vpn_secrets(stage, bundle):
    for key, name in (('vpn_password', 'vpn-password'), ('vpn_token', 'vpn-token')):
        if key in bundle:
            write(stage / 'config/secrets' / name, (bundle[key] + '\n').encode())


def safe_extract(archive, target):
    with tarfile.open(archive, 'r:gz') as package:
        for entry in package.getmembers():
            if not entry.isfile() or not (target / entry.name).resolve().is_relative_to(target.resolve()):
                raise ValueError('Invalid source archive')
        package.extractall(target, filter='data')


def install_ui(archive, destination):
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as package:
        for entry in package.getmembers():
            if entry.isdir():
                continue
            if not entry.isfile() or not (destination / entry.name).resolve().is_relative_to(destination.resolve()):
                raise ValueError('Invalid dashboard archive')
            target = destination / entry.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(package.extractfile(entry).read())
    if not (destination / 'index.html').is_file():
        raise ValueError('Dashboard archive has no index.html')
    (destination / 'config.js').write_text("window.__METACUBEXD_CONFIG__ = {defaultBackendURL: window.location.origin, githubToken: ''};\n")


def download_subscription(stage, config, candidate_data):
    cache = candidate_data / 'subscription/current.yaml'
    if cache.is_file():
        return cache
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = {**os.environ, 'HOME_GATEWAY_DATA': str(candidate_data),
                   'HOME_GATEWAY_CONFIG': str(stage / 'config/gateway.yaml')}
    code = (
        'import importlib, pathlib, sys\n'
        'stage, image, destination = sys.argv[1:4]\n'
        'sys.path[:0] = [stage, image]\n'
        'module = importlib.import_module("update-subscription")\n'
        'config = module.load_config()\n'
        'pathlib.Path(destination).write_bytes(module.download(config["subscription"]))\n'
    )
    run([sys.executable, '-c', code, str(stage), str(stage / 'image'), str(cache)],
        env=environment, timeout=180)
    return cache


def main():
    global PHASE
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args()
    bundle = json.load(sys.stdin)
    PROJECT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.stage-', dir=PROJECT) as temporary:
        stage = pathlib.Path(temporary)
        safe_extract(args.source, stage)
        sys.path.insert(0, str(stage / 'tools'))
        from ssh_access import target_access, snapshot_access, write_access, restore_access
        ssh_target = target_access(bundle['ssh_access']) if bundle.get('ssh_access') else None
        versions = json.loads((stage / 'versions.json').read_text())
        if bundle['version'] != versions['version']:
            raise ValueError('Deployment version mismatch')
        if hashlib.sha256((stage / 'image/mihomo').read_bytes()).hexdigest() != versions['mihomo']['binary_sha256']:
            raise ValueError('Mihomo checksum mismatch')
        if hashlib.sha256((stage / 'artifacts/dashboard.tgz').read_bytes()).hexdigest() != versions['dashboard']['sha256']:
            raise ValueError('Dashboard checksum mismatch')
        for name in ('mihomo', 'vpn-hook.py', 'diagnostics.py'):
            (stage / 'image' / name).chmod(0o755)
        config = bundle['runtime']
        write(stage / 'config/gateway.yaml', yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode())
        write_vpn_secrets(stage, bundle)
        policy = config.get('policy')
        policy_enabled = isinstance(policy, dict) and policy.get('enabled', False)
        if bundle.get('policy_bundle') is not None:
            if not policy_enabled:
                raise ValueError('Policy bundle provided but policy is disabled')
            if not isinstance(bundle['policy_bundle'], str):
                raise ValueError('Invalid policy bundle')
            archive = stage / '.policy.tar.gz'
            archive.write_bytes(base64.b64decode(bundle['policy_bundle'], validate=True))
            destination = stage / 'config/policy'
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            safe_extract(archive, destination)
            archive.unlink(missing_ok=True)
            private_tree(destination)
        elif policy_enabled and (PROJECT / 'config/policy').is_dir():
            shutil.copytree(PROJECT / 'config/policy', stage / 'config/policy')
        private_tree(stage / 'config')
        data = PROJECT / 'data'
        data.mkdir(mode=0o700, exist_ok=True)
        restored = []
        selected = None
        candidate_data = data
        if bundle.get('restore'):
            # Only durable data is applied; operator configuration remains authoritative.
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(bundle['restore'])), mode='r:gz') as archive:
                allowed = {'data/subscription/current.yaml', 'data/subscription/previous.yaml'}
                allowed.update('data/mihomo/' + name for name in ('geoip.dat', 'geosite.dat', 'Country.mmdb', 'ASN.mmdb'))
                selected = json.load(archive.extractfile('snapshot.json'))['selected']
                for entry in archive.getmembers():
                    if not entry.isfile():
                        raise ValueError('Invalid restore entry')
                    if entry.name in allowed:
                        write(stage / 'restore' / entry.name, archive.extractfile(entry).read())
                        restored.append(entry.name)
            candidate_data = stage / 'restore/data'
        if config.get('subscription', {}).get('enabled', False):
            cache = download_subscription(stage, config, candidate_data)
            subscription = yaml.safe_load(cache.read_bytes())
        else:
            subscription = None
        os.environ['HOME_GATEWAY_DATA'] = str(candidate_data)
        os.environ['HOME_GATEWAY_CONFIG'] = str(stage / 'config/gateway.yaml')
        sys.path.insert(0, str(stage / 'image'))
        render = importlib.import_module('configuration').render_mihomo
        generated = render(config, subscription)
        write(stage / 'validation.yaml', yaml.safe_dump(generated, allow_unicode=True, sort_keys=False).encode())
        PHASE = 'validate'
        if ssh_target:
            write(stage / 'authorized_keys', ssh_target['body'])
            checked = run(['ssh-keygen', '-lf', str(stage / 'authorized_keys')])
            if len(checked.splitlines()) != ssh_target['count']:
                raise ValueError('SSH public-key validation failed')
        (candidate_data / 'mihomo').mkdir(parents=True, exist_ok=True)
        run([str(stage / 'image/mihomo'), '-t', '-d', str(candidate_data / 'mihomo'),
             '-f', str(stage / 'validation.yaml')], timeout=60)
        validation_code = (
            'import sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from runtime import CONFIG, load_config\n'
            'from vpn_auth import openconnect_command\n'
            'from usage import Ledger\n'
            'value = load_config()\n'
            'vpn = value.get("vpn", {})\n'
            'openconnect_command(vpn, CONFIG.parent) if vpn.get("enabled", True) else None\n'
        )
        validation_environment = {**os.environ, 'HOME_GATEWAY_DATA': str(candidate_data),
                                  'HOME_GATEWAY_CONFIG': str(stage / 'config/gateway.yaml')}
        run([sys.executable, '-c', validation_code, str(stage / 'image')], env=validation_environment)
        install_ui(stage / 'artifacts/dashboard.tgz', stage / 'ui')
        if args.validate_only:
            print(json.dumps({'state': 'validated', 'version': versions['version'],
                              'running_gateway_unchanged': True}))
            return
        backup = data / 'backups' / ('deploy-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        backup.mkdir(parents=True, mode=0o700)
        ssh_before = snapshot_access(ssh_target) if ssh_target else None
        ssh_applied = False
        if ssh_before and ssh_before['body'] is not None:
            write(backup / 'ssh/authorized_keys', ssh_before['body'])
        files = [p for p in stage.iterdir() if p.is_file() and p.suffix in ('.py', '.sh')]
        files.append(stage / 'versions.json')
        for directory in ('image', 'config'):
            if (PROJECT / directory).exists():
                shutil.copytree(PROJECT / directory, backup / directory)
        for path in files:
            original = PROJECT / path.name
            if original.exists():
                shutil.copy2(original, backup / path.name)
        ui = data / 'mihomo/ui'
        if ui.exists():
            shutil.copytree(ui, backup / 'ui')
        for name in restored:
            if (PROJECT / name).exists():
                target = backup / 'runtime-data' / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(PROJECT / name, target)
        PHASE = 'apply'
        subprocess.run(['systemctl', 'stop', 'home-gateway'], capture_output=True, timeout=45)
        try:
            for path in files:
                shutil.copy2(path, PROJECT / path.name)
            for directory in ('image', 'config'):
                target = PROJECT / directory
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(stage / directory, target)
            for legacy in ('compose.yaml', '.env'):
                (PROJECT / legacy).unlink(missing_ok=True)
            if ui.exists():
                shutil.rmtree(ui)
            shutil.copytree(stage / 'ui', ui)
            for name in restored:
                write(PROJECT / name, (stage / 'restore' / name).read_bytes())
            # Explicit maintenance starts get a fresh budget, including the DNS watcher.
            # Missing units are expected during the first installation.
            subprocess.run(['systemctl', 'reset-failed', 'home-gateway', 'home-gateway-dns'],
                           capture_output=True, timeout=40)
            run(['bash', str(PROJECT / 'install-guest.sh')])
            run(['bash', str(PROJECT / 'install-subscription.sh')])
            run(['systemctl', 'reset-failed', 'home-gateway', 'home-gateway-dns'])
            run(['systemctl', 'restart', 'home-gateway-base', 'home-gateway-dns'])
            run(['systemctl', 'reset-failed', 'home-gateway'])
            run(['systemctl', 'start', 'home-gateway'])
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                status = json.loads((data / 'status.json').read_text()) if (data / 'status.json').exists() else {}
                recent = (data / 'status.json').exists() and time.time() - (data / 'status.json').stat().st_mtime < 3
                proxy_ready = not config['clash'].get('enabled', True) or status.get('transparent_proxy')
                vpn_ready = not config['vpn'].get('enabled', True) or status.get('vpn_connected')
                if recent and proxy_ready and vpn_ready:
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Gateway did not recover after deployment')
            if selected is not None:
                sys.path.insert(0, str(PROJECT))
                updater = importlib.import_module('update-subscription')
                updater.restore_selections(config, selected)
                sys.path.remove(str(PROJECT))
            if ssh_target:
                ssh_applied = True
                write_access(ssh_target, ssh_target['body'])
        except Exception:
            PHASE = 'rollback'
            if ssh_applied:
                restore_access(ssh_target, ssh_before)
            subprocess.run(['systemctl', 'stop', 'home-gateway'], capture_output=True, timeout=45)
            if not (backup / 'install-guest.sh').exists():
                raise RuntimeError('Initial deployment failed; inspect the private deployment log before retrying') from None
            for path in files:
                old = backup / path.name
                if old.exists():
                    shutil.copy2(old, PROJECT / path.name)
            for directory in ('image', 'config'):
                target = PROJECT / directory
                if target.exists():
                    shutil.rmtree(target)
                if (backup / directory).exists():
                    shutil.copytree(backup / directory, target)
            if ui.exists():
                shutil.rmtree(ui)
            if (backup / 'ui').exists():
                shutil.copytree(backup / 'ui', ui)
            for name in restored:
                original = backup / 'runtime-data' / name
                if original.exists():
                    write(PROJECT / name, original.read_bytes())
                else:
                    (PROJECT / name).unlink(missing_ok=True)
            run(['bash', str(PROJECT / 'install-guest.sh')])
            if (backup / 'install-subscription.sh').exists():
                run(['bash', str(PROJECT / 'install-subscription.sh')])
            run(['systemctl', 'reset-failed', 'home-gateway', 'home-gateway-dns'])
            run(['systemctl', 'restart', 'home-gateway-base', 'home-gateway-dns', 'home-gateway'])
            raise RuntimeError('Deployment failed; the previous release was restored') from None
        # Retain legacy credentials only in the private rollback directory.
        for old in (data / 'gateway.yaml', data / 'secrets/vpn-password'):
            if old.exists():
                saved = backup / 'legacy' / old.relative_to(data)
                saved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(old, saved)
                old.unlink()
        receipt = {'state': 'success', 'version': versions['version'], 'backup': str(backup),
                   'updated_at': datetime.datetime.now().astimezone().isoformat()}
        if ssh_target:
            receipt['ssh_authorized_keys'] = ssh_target['count']
        write(data / 'deployment.json', (json.dumps(receipt, indent=2) + '\n').encode())
        (data / 'deployment-error.log').unlink(missing_ok=True)
        print(json.dumps(receipt))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'state': 'failed', 'phase': PHASE, 'error': type(error).__name__}), file=sys.stderr)
        raise SystemExit(1)
