"""Root-side transaction: build/validate first, then replace code and configuration."""
import argparse
import base64
from contextlib import closing
import datetime
import hashlib
import importlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_bytes(body)
    path.chmod(mode)


def write_vpn_secrets(stage, bundle):
    for key, name in (('vpn_password', 'vpn-password'), ('vpn_token', 'vpn-token')):
        if key in bundle:
            write(stage / 'config/secrets' / name, (bundle[key] + '\n').encode())


def snapshot_usage(data, backup):
    source = data / 'usage.sqlite3'
    if source.exists():
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as current:
            with closing(sqlite3.connect(backup / 'usage.sqlite3')) as target:
                current.backup(target)
        (backup / 'usage.sqlite3').chmod(0o600)


def restore_usage(data, backup, existed):
    saved = backup / 'usage.sqlite3'
    if saved.exists() or not existed:
        # The owning gateway container has already stopped before rollback.
        for suffix in ('-wal', '-shm'):
            (data / ('usage.sqlite3' + suffix)).unlink(missing_ok=True)
        if saved.exists():
            temporary = data / 'usage.sqlite3.restore'
            shutil.copy2(saved, temporary)
            temporary.replace(data / 'usage.sqlite3')
        else:
            (data / 'usage.sqlite3').unlink(missing_ok=True)


def image_recipe(project):
    digest = hashlib.sha256()
    digest.update(json.loads((project / 'versions.json').read_text())['base_image'].encode())
    paths = list((project / 'image').glob('*.py')) + list((project / 'image/licenses').glob('*'))
    paths += [project / 'image' / name for name in ('Dockerfile', '.dockerignore', 'mihomo')]
    for path in sorted(paths):
        digest.update(path.relative_to(project).as_posix().encode() + b'\0' + path.read_bytes())
    return digest.hexdigest()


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


def prepare_mihomo(config, data, stage):
    """Optional proxy inputs must not make a VPN-only deployment depend on HTTP."""
    from topology import component_enabled
    if not component_enabled(config, 'clash'):
        return False
    subscription = None
    if component_enabled(config, 'subscription', False):
        path = data / 'subscription/current.yaml'
        if not path.is_file():
            sys.path.insert(0, str(stage))
            module = importlib.import_module('update-subscription')
            write(path, module.download(config['subscription']))
        subscription = yaml.safe_load(path.read_bytes())
    render = importlib.import_module('configuration').render_mihomo
    generated = render(config, subscription)
    write(stage / 'validation.yaml', yaml.safe_dump(generated, allow_unicode=True, sort_keys=False).encode())
    return True


def main():
    global PHASE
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
        previous = json.loads((PROJECT / 'data/deployment.json').read_text()) if (PROJECT / 'data/deployment.json').exists() else {}
        if bundle['image'] != versions['image'] or bundle['version'] != versions['version']:
            raise ValueError('Deployment version mismatch')
        if hashlib.sha256((stage / 'image/mihomo').read_bytes()).hexdigest() != versions['mihomo']['binary_sha256']:
            raise ValueError('Mihomo checksum mismatch')
        if hashlib.sha256((stage / 'artifacts/dashboard.tgz').read_bytes()).hexdigest() != versions['dashboard']['sha256']:
            raise ValueError('Dashboard checksum mismatch')
        config = bundle['runtime']
        sys.path.insert(0, str(stage / 'image'))
        from topology import component_enabled
        from firewall import render_base
        # Validate the supported host policy without touching the kernel.
        render_base(config, {'up': False, 'prefixes': [], 'dns': [], 'domains': []})
        write(stage / 'config/gateway.yaml', yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode())
        write_vpn_secrets(stage, bundle)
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
        os.environ['HOME_GATEWAY_DATA'] = str(candidate_data)
        sys.path.insert(0, str(stage / 'image'))
        validate_mihomo = prepare_mihomo(config, candidate_data, stage)
        PHASE = 'build'
        recipe = image_recipe(stage)
        build_record = data / 'builds' / (recipe + '.json')
        candidate_image = None
        if build_record.exists() and not bundle.get('rebuild'):
            record = json.loads(build_record.read_text())
            try:
                candidate_image = run(['docker', 'image', 'inspect', record['image_id'], '--format', '{{.Id}}']).decode().strip()
            except RuntimeError:
                pass
        if previous.get('image') == bundle['image'] and not bundle.get('rebuild'):
            try:
                image_id = run(['docker', 'image', 'inspect', previous['image_id'], '--format', '{{.Id}}']).decode().strip()
                if image_id == previous['image_id'] and recipe == image_recipe(PROJECT):
                    candidate_image = image_id
            except (OSError, ValueError, KeyError, RuntimeError):
                pass
        if candidate_image is None:
            candidate_image = 'home-gateway:build-' + uuid.uuid4().hex
            run(['docker', 'build', '--network=host', '--build-arg', 'BASE_IMAGE=' + versions['base_image'],
                 '-t', candidate_image, str(stage / 'image')], timeout=300)
        candidate_id = run(['docker', 'image', 'inspect', candidate_image, '--format', '{{.Id}}']).decode().strip()
        PHASE = 'validate'
        if ssh_target:
            write(stage / 'authorized_keys', ssh_target['body'])
            checked = run(['ssh-keygen', '-lf', str(stage / 'authorized_keys')])
            if len(checked.splitlines()) != ssh_target['count']:
                raise ValueError('SSH public-key validation failed')
        if validate_mihomo:
            run(['docker', 'run', '--rm', '--network=none', '--entrypoint', 'mihomo',
                 '-v', str(candidate_data) + ':/data:ro', '-v', str(stage / 'validation.yaml') + ':/validate.yaml:ro',
                 candidate_image, '-t', '-d', '/data/mihomo', '-f', '/validate.yaml'])
        run(['docker', 'run', '--rm', '--network=none', '--entrypoint', 'python3',
             '-v', str(stage / 'config') + ':/config:ro', candidate_image, '-c',
             'from runtime import CONFIG,load_config;from vpn_auth import openconnect_command;from usage import Ledger;'
             'v=load_config().get("vpn",{});'
             'openconnect_command(v,CONFIG.parent) if v.get("enabled",True) else None'])
        write(build_record, json.dumps({'recipe': recipe, 'image_id': candidate_id}).encode())
        install_ui(stage / 'artifacts/dashboard.tgz', stage / 'ui')
        if args.validate_only:
            print(json.dumps({'state': 'validated', 'version': versions['version'], 'running_gateway_unchanged': True}))
            return
        backup = data / 'backups' / ('deploy-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        backup.mkdir(parents=True, mode=0o700)
        ssh_before = snapshot_access(ssh_target) if ssh_target else None
        ssh_applied = False
        if ssh_before and ssh_before['body'] is not None:
            write(backup / 'ssh/authorized_keys', ssh_before['body'])
        files = [p for p in stage.iterdir() if p.is_file() and p.suffix in ('.py', '.sh')]
        files += [stage / 'compose.yaml', stage / 'versions.json']
        for directory in ('image', 'config'):
            if (PROJECT / directory).exists():
                shutil.copytree(PROJECT / directory, backup / directory)
        for path in files:
            original = PROJECT / path.name
            if original.exists():
                shutil.copy2(original, backup / path.name)
        if (PROJECT / '.env').exists():
            shutil.copy2(PROJECT / '.env', backup / '.env')
            if previous.get('image_id'):
                rollback_image = 'home-gateway:rollback-' + backup.name.removeprefix('deploy-')
                run(['docker', 'tag', previous['image_id'], rollback_image])
                lines = (backup / '.env').read_text().splitlines()
                lines = ['GATEWAY_IMAGE=' + rollback_image if line.startswith('GATEWAY_IMAGE=') else line for line in lines]
                write(backup / '.env', ('\n'.join(lines) + '\n').encode())
        ui = data / 'mihomo/ui'
        if ui.exists():
            shutil.copytree(ui, backup / 'ui')
        for name in restored:
            if (PROJECT / name).exists():
                target = backup / 'runtime-data' / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PROJECT / name, target)
        PHASE = 'apply'
        usage_existed = (data / 'usage.sqlite3').exists()
        try:
            run(['systemctl', 'stop', 'home-gateway'], timeout=45)
            snapshot_usage(data, backup)
            for path in files:
                shutil.copy2(path, PROJECT / path.name)
            for directory in ('image', 'config'):
                target = PROJECT / directory
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(stage / directory, target)
            # Boot uses a deployment-specific tag; a later preflight cannot change it.
            runtime_image = 'home-gateway:deployed-' + uuid.uuid4().hex
            run(['docker', 'tag', candidate_id, runtime_image])
            run(['docker', 'tag', candidate_id, bundle['image']])
            write(PROJECT / '.env', ('GATEWAY_IMAGE=' + runtime_image + '\nGATEWAY_BASE_IMAGE=' + versions['base_image'] + '\n').encode())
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
                proxy_ready = not component_enabled(config, 'clash') or status.get('transparent_proxy')
                vpn_ready = not component_enabled(config, 'vpn') or status.get('vpn_connected')
                usage_ready = True
                if component_enabled(config, 'clash') and config.get('usage', {}).get('require_history') and component_enabled(config, 'usage'):
                    usage_status = json.loads((data / 'usage-status.json').read_text()) if (data / 'usage-status.json').exists() else {}
                    usage_ready = (usage_status.get('state') == 'running' and usage_status.get('mode') == 'close-history'
                                   and usage_status.get('pid') == status.get('components', {}).get('usage', {}).get('pid')
                                   and usage_status.get('history_instance') is not None
                                   and usage_status.get('committed_history_instance') == usage_status.get('history_instance')
                                   and time.time() * 1000 - usage_status.get('updated_ms', 0) < 10000)
                if recent and proxy_ready and vpn_ready and usage_ready:
                    from diagnostics import direct_socks_status
                    direct = direct_socks_status(config)
                    if direct.get('enabled') and not direct['ready']:
                        time.sleep(1)
                        continue
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Gateway did not recover after deployment')
            if selected is not None:
                sys.path.insert(0, str(PROJECT))
                updater = importlib.import_module('update-subscription')
                updater.restore_selections(config, selected)
            if ssh_target:
                ssh_applied = True
                write_access(ssh_target, ssh_target['body'])
        except Exception:
            PHASE = 'rollback'
            if ssh_applied:
                restore_access(ssh_target, ssh_before)
            run(['systemctl', 'stop', 'home-gateway'], timeout=45)
            restore_usage(data, backup, usage_existed)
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
            if (backup / '.env').exists():
                shutil.copy2(backup / '.env', PROJECT / '.env')
            else:
                (PROJECT / '.env').unlink(missing_ok=True)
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
        receipt = {'state': 'success', 'version': versions['version'], 'image': bundle['image'],
                   'mihomo': versions['mihomo'],
                   'image_id': candidate_id, 'runtime_image': runtime_image,
                   'backup': str(backup), 'updated_at': datetime.datetime.now().astimezone().isoformat()}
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
