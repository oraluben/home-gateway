"""Privilege-separated local deployment, staging validation, rollback, and GPG backups."""
import argparse
import base64
import concurrent.futures
import copy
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
import uuid
import yaml

try:
    from . import config as _config
    from . import subscription as _sub
except ImportError:
    import config as _config
    import subscription as _sub

DEFAULT_CONFIG_PASS = 'home-gateway/deployment'
PHASE = 'unpack'

STATE_FILES = {'snapshot.json', 'versions.json', 'config/gateway.yaml',
               'config/secrets/vpn-password', 'config/secrets/vpn-token',
               'data/subscription/current.yaml', 'data/subscription/previous.yaml'}
STATE_FILES.update('data/mihomo/' + name for name in ('geoip.dat', 'geosite.dat', 'Country.mmdb', 'ASN.mmdb'))


def json_object(body):
    try:
        value = json.loads(body)
    except ValueError:
        raise ValueError('Invalid configuration JSON; decrypted contents are not logged') from None
    if not isinstance(value, dict):
        raise ValueError('Configuration must be a JSON object')
    return value


def secret(entry):
    if (not isinstance(entry, str) or not entry or entry.startswith('-')
            or any(c in entry for c in ('\n', '\r', '\0'))):
        raise ValueError('Invalid credential entry')
    result = subprocess.run(['pass', 'show', entry], capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Credential could not be decrypted; unlock GPG first')
    value = result.stdout.rstrip(b'\r\n').decode()
    if not value:
        raise ValueError('An empty credential was returned')
    return value


def config_source(path=None):
    if path or os.environ.get('HOME_GATEWAY_DEPLOYMENT'):
        return str(path or os.environ['HOME_GATEWAY_DEPLOYMENT'])
    return 'pass:' + DEFAULT_CONFIG_PASS


def load_deployment(path=None):
    source = config_source(path)
    if source.startswith('pass:'):
        value = json_object(secret(source[5:]))
    else:
        value = json_object(pathlib.Path(source).expanduser().read_text())
        if 'config_pass' in value:
            value = json_object(secret(value['config_pass']))
    return value


def host_inputs(config):
    return {
        'network': config['network'],
        'interface': config['runtime']['network']['interface'],
        'vpn_interface': config['runtime'].get('vpn', {}).get('interface', 'vpn0'),
        'controller': config['runtime']['mihomo'].get('external-controller', '127.0.0.1:9090'),
        'tailscale_exit': config['runtime']['network'].get('tailscale_exit', False),
    }


def policy_archive(source):
    root = pathlib.Path(source).expanduser()
    if not root.is_dir():
        raise ValueError('Policy directory is missing')
    if not (root / 'policy.yaml').is_file():
        raise ValueError('Policy directory does not contain policy.yaml')
    files = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        directory = pathlib.Path(directory)
        for name in dirnames:
            if (directory / name).is_symlink():
                raise ValueError('Policy directory must not contain symlinked directories')
        for name in sorted(filenames):
            path = directory / name
            if path.is_file():
                files.append(path)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for path in files:
            body = path.read_bytes()
            entry = tarfile.TarInfo(path.relative_to(root).as_posix())
            entry.size, entry.mode, entry.mtime = len(body), 0o600, 0
            archive.addfile(entry, io.BytesIO(body))
    return base64.b64encode(stream.getvalue()).decode()


def materialize(config):
    runtime = copy.deepcopy(config['runtime'])
    if config.get('network', {}).get('address'):
        runtime.setdefault('network', {})['address'] = config['network']['address']
    profiles = (json_object(secret(config['vpn_profiles_pass'])) if config.get('vpn_profiles_pass')
                else json_object(pathlib.Path(config['vpn_profiles_file']).expanduser().read_text()))
    if 'profiles_pass' in profiles:
        profiles = json_object(secret(profiles['profiles_pass']))
    vpn = profiles[config['vpn_profile']]
    runtime.setdefault('vpn', {}).update(server=vpn['server'], username=vpn['username'])
    for key in ('password_file', 'token_mode', 'token_file'):
        runtime['vpn'].pop(key, None)
    bundle = {'runtime': runtime}
    if not vpn.get('credential') and not vpn.get('token'):
        raise ValueError('VPN profile requires a password or a TOTP token')
    secret_keys = {
        'subscription_url': config['secrets']['subscription_url'],
        'controller': config['secrets']['controller'],
    }
    if vpn.get('credential'):
        secret_keys['vpn_password'] = vpn['credential']
    if vpn.get('token'):
        if vpn['token'].get('mode') != 'totp':
            raise ValueError('Only TOTP token profiles are supported')
        secret_keys['vpn_token'] = vpn['token']['credential']
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(secret_keys)) as pool:
        futures = {name: pool.submit(secret, entry) for name, entry in secret_keys.items()}
        resolved = {name: future.result() for name, future in futures.items()}
    if 'vpn_password' in resolved:
        runtime['vpn']['password_file'] = 'secrets/vpn-password'
        bundle['vpn_password'] = resolved['vpn_password']
    if 'vpn_token' in resolved:
        runtime['vpn'].update(token_mode='totp', token_file='secrets/vpn-token')
        bundle['vpn_token'] = _config.validate_totp(resolved['vpn_token'],
                                                    vpn['token'].get('encoding'))
    runtime.setdefault('subscription', {})['url'] = resolved['subscription_url']
    runtime.setdefault('mihomo', {})['secret'] = resolved['controller']
    policy_dir = config.get('policy_dir')
    if not isinstance(policy_dir, str) or not policy_dir:
        raise ValueError('policy_dir is required for deployment')
    bundle['policy_dir'] = policy_archive(policy_dir)
    return bundle


def allowed_state(name):
    if name in STATE_FILES:
        return True
    path = pathlib.PurePosixPath(name)
    return path.parts[:2] == ('config', 'policy') and len(path.parts) > 2 and '..' not in path.parts


def inspect_snapshot(body):
    with tarfile.open(fileobj=io.BytesIO(body), mode='r:gz') as archive:
        entries = archive.getmembers()
        if len({entry.name for entry in entries}) != len(entries):
            raise ValueError('Duplicate snapshot entries')
        if any(not entry.isfile() or not allowed_state(entry.name) for entry in entries):
            raise ValueError('Unexpected snapshot contents')
        names = {entry.name for entry in entries}
        if not {'snapshot.json', 'versions.json', 'config/gateway.yaml', 'data/subscription/current.yaml'} <= names:
            raise ValueError('Incomplete snapshot')
        metadata = json.load(archive.extractfile('snapshot.json'))
        if metadata.get('format') != 1:
            raise ValueError('Unsupported snapshot format')
        return metadata, len(entries)


def decrypt_snapshot(path):
    result = subprocess.run(['gpg', '--batch', '--decrypt', str(path)], capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError('Backup decryption failed; unlock GPG first')
    inspect_snapshot(result.stdout)
    return result.stdout


MAX_BACKUPS = 5


def file_sha256(path):
    with pathlib.Path(path).open('rb') as stream:
        if hasattr(hashlib, 'file_digest'):
            return hashlib.file_digest(stream, 'sha256').hexdigest()
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        return digest.hexdigest()


def write_private(path, body, mode=0o600):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:8]}.tmp')
    try:
        temporary.write_bytes(body)
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def link_or_copy_file(source, destination, mode=None):
    source, destination = pathlib.Path(source), pathlib.Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    if not source.is_symlink():
        st = source.stat()
        if st.st_uid == os.geteuid() and (mode is None or (st.st_mode & 0o777) == mode):
            try:
                os.link(source, destination)
                return
            except OSError:
                pass
    shutil.copy2(source, destination)
    if mode is not None:
        destination.chmod(mode)


def link_or_copy_tree(source, destination):
    source, destination = pathlib.Path(source), pathlib.Path(destination)
    src_mode = source.stat().st_mode & 0o777
    destination.mkdir(parents=True, exist_ok=True, mode=src_mode)
    destination.chmod(src_mode)
    for root, dirs, files in os.walk(source, followlinks=False):
        rel = pathlib.Path(root).relative_to(source)
        target_root = destination / rel
        for dname in dirs:
            src_dir = pathlib.Path(root) / dname
            dst_dir = target_root / dname
            dmode = src_dir.stat().st_mode & 0o777
            dst_dir.mkdir(exist_ok=True, mode=dmode)
            dst_dir.chmod(dmode)
        for fname in files:
            src_file = pathlib.Path(root) / fname
            link_or_copy_file(src_file, target_root / fname)


def prune_backups(backups_dir, keep=MAX_BACKUPS):
    backups_dir = pathlib.Path(backups_dir)
    if not backups_dir.is_dir():
        return
    entries = sorted((p for p in backups_dir.iterdir() if p.is_dir() and p.name.startswith('deploy-')),
                     key=lambda p: p.name)
    for stale in entries[:-keep]:
        shutil.rmtree(stale, ignore_errors=True)


def private_tree(path):
    path = pathlib.Path(path)
    if not path.exists():
        return
    for root, _, files in os.walk(path):
        os.chmod(root, 0o700)
        for name in files:
            os.chmod(os.path.join(root, name), 0o600)


def write_vpn_secrets(stage, bundle):
    for key, name in (('vpn_password', 'vpn-password'), ('vpn_token', 'vpn-token')):
        if key in bundle:
            write_private(stage / 'config/secrets' / name, (bundle[key] + '\n').encode())


def safe_extract(archive, target):
    target = pathlib.Path(target)
    with tarfile.open(archive, 'r:gz') as package:
        for entry in package.getmembers():
            if not entry.isfile() or not (target / entry.name).resolve().is_relative_to(target.resolve()):
                raise ValueError('Invalid archive entry')
        package.extractall(target, filter='data')


def install_ui(archive, destination):
    destination = pathlib.Path(destination)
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
    (destination / 'config.js').write_text(
        "window.__METACUBEXD_CONFIG__ = {defaultBackendURL: window.location.origin, githubToken: ''};\n"
    )


def _run_checked(command, project, **kwargs):
    result = subprocess.run(command, capture_output=True, timeout=kwargs.pop('timeout', 40), **kwargs)
    if result.returncode:
        write_private(project / 'data/deployment-error.log', json.dumps({
            'phase': PHASE, 'command': command[0], 'exit': result.returncode,
            'stdout': result.stdout.decode(errors='replace')[-8192:],
            'stderr': result.stderr.decode(errors='replace')[-8192:],
        }).encode())
        raise RuntimeError('Operation failed: ' + command[0])
    return result.stdout


def install_systemd_units(project, config):
    networkd_dropin = pathlib.Path('/etc/systemd/networkd.conf.d/90-home-gateway.conf')
    networkd_dropin.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    networkd_dropin.write_text('[Network]\nManageForeignRoutingPolicyRules=no\n')
    networkd_dropin.chmod(0o644)

    (project / 'gatewayctl').chmod(0o755)
    (project / 'bin/mihomo').chmod(0o755)
    (project / 'gateway/vpn_hook.py').chmod(0o755)
    for link_path, target in (
        (pathlib.Path('/usr/local/bin/gatewayctl'), project / 'gatewayctl'),
        (pathlib.Path('/usr/local/bin/mihomo'), project / 'bin/mihomo'),
    ):
        tmp_link = link_path.with_suffix('.tmp')
        tmp_link.unlink(missing_ok=True)
        tmp_link.symlink_to(target)
        tmp_link.replace(link_path)

    units_dir = pathlib.Path('/etc/systemd/system')
    for legacy_unit in ('home-gateway-dns.service', 'home-gateway-tailscale-policy.service'):
        if (units_dir / legacy_unit).exists():
            subprocess.run(['systemctl', 'disable', '--now', legacy_unit], capture_output=True, timeout=30)
            (units_dir / legacy_unit).unlink(missing_ok=True)

    (units_dir / 'home-gateway-base.service').write_text(f'''[Unit]
Description=Home gateway base firewall, NAT, and DNS listener
After=network-online.target systemd-resolved.service
Wants=network-online.target
Before=home-gateway.service

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=HOME_GATEWAY_ROOT={project}
Environment=HOME_GATEWAY_DATA={project}/data
Environment=HOME_GATEWAY_CONFIG={project}/config/gateway.yaml
ExecStart=/usr/bin/python3 -m gateway.daemon --apply-base
WorkingDirectory={project}

[Install]
WantedBy=multi-user.target
''')
    (units_dir / 'home-gateway.service').write_text(f'''[Unit]
Description=Home gateway proxy, VPN, DNS, and accounting daemon
After=network-online.target home-gateway-base.service
Requires=home-gateway-base.service
StartLimitIntervalSec=infinity
StartLimitBurst=3

[Service]
Type=simple
WorkingDirectory={project}
RuntimeDirectory=home-gateway
RuntimeDirectoryMode=0700
Environment=HOME_GATEWAY_ROOT={project}
Environment=HOME_GATEWAY_DATA={project}/data
Environment=HOME_GATEWAY_RUN=/run/home-gateway
Environment=HOME_GATEWAY_CONFIG={project}/config/gateway.yaml
Environment=SAFE_PATHS={project}/config/policy
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -m gateway.daemon
ExecStopPost=-/usr/bin/python3 -m gateway.daemon --stop-post
Restart=on-failure
RestartSec=5
TimeoutStopSec=40

[Install]
WantedBy=multi-user.target
''')

    interval = int(config.get('subscription', {}).get('interval_seconds', 86400))
    if not 900 <= interval <= 7 * 86400:
        raise ValueError('The subscription interval must be between 15 minutes and seven days')
    (units_dir / 'home-gateway-subscription.service').write_text(f'''[Unit]
Description=Refresh the gateway Clash subscription
After=home-gateway.service network-online.target
Requires=home-gateway.service

[Service]
Type=oneshot
WorkingDirectory={project}
Environment=HOME_GATEWAY_ROOT={project}
Environment=HOME_GATEWAY_DATA={project}/data
Environment=HOME_GATEWAY_CONFIG={project}/config/gateway.yaml
Environment=SAFE_PATHS={project}/config/policy
ExecStart=/usr/bin/python3 -m gateway.subscription
TimeoutStartSec=120
UMask=0077
''')
    (units_dir / 'home-gateway-subscription.timer').write_text(f'''[Unit]
Description=Daily gateway subscription refresh

[Timer]
OnBootSec=3min
OnUnitActiveSec={interval}s
AccuracySec=1min

[Install]
WantedBy=timers.target
''')

    _run_checked(['systemctl', 'daemon-reload'], project)
    _run_checked(['systemctl', 'enable', 'home-gateway-base', 'home-gateway'], project)
    if config.get('subscription', {}).get('enabled', False):
        _run_checked(['systemctl', 'enable', 'home-gateway-subscription.timer'], project)
    else:
        subprocess.run(['systemctl', 'disable', '--now', 'home-gateway-subscription.timer'],
                       capture_output=True, timeout=30)


def _installed_versions_match(existing_project, section, key, expected):
    if existing_project is None:
        return False
    vpath = pathlib.Path(existing_project) / 'versions.json'
    if not vpath.is_file() or vpath.stat().st_uid != os.geteuid():
        return False
    try:
        installed = json.loads(vpath.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(installed, dict) and installed.get(section, {}).get(key) == expected


def stage_from_repo(repo, stage, existing_project=None):
    repo = pathlib.Path(repo).resolve()
    versions = json.loads((repo / 'versions.json').read_text())
    mihomo_src = repo / 'artifacts/mihomo'
    dashboard_src = repo / 'artifacts/dashboard.tgz'
    if not mihomo_src.is_file() or not dashboard_src.is_file():
        raise ValueError('Missing fetched artifacts; run `python3 tools/fetch-artifacts.py` first')
    expected_mihomo = versions['mihomo']['binary_sha256']
    if file_sha256(mihomo_src) != expected_mihomo:
        raise ValueError('Mihomo binary checksum mismatch')
    if file_sha256(dashboard_src) != versions['dashboard']['sha256']:
        raise ValueError('Dashboard checksum mismatch')
    shutil.copy2(repo / 'versions.json', stage / 'versions.json')
    shutil.copy2(repo / 'gatewayctl', stage / 'gatewayctl')
    (stage / 'gatewayctl').chmod(0o755)
    (stage / 'gateway').mkdir(mode=0o755)
    for path in sorted((repo / 'gateway').glob('*.py')):
        shutil.copy2(path, stage / 'gateway' / path.name)
    (stage / 'gateway/vpn_hook.py').chmod(0o755)
    (stage / 'bin').mkdir(mode=0o755)
    installed_mihomo = pathlib.Path(existing_project) / 'bin/mihomo' if existing_project else None
    if (installed_mihomo and installed_mihomo.is_file()
            and _installed_versions_match(existing_project, 'mihomo', 'binary_sha256', expected_mihomo)
            and installed_mihomo.stat().st_size == mihomo_src.stat().st_size):
        link_or_copy_file(installed_mihomo, stage / 'bin/mihomo', mode=0o755)
    else:
        shutil.copy2(mihomo_src, stage / 'bin/mihomo')
        (stage / 'bin/mihomo').chmod(0o755)
    licenses_src = repo / 'artifacts/licenses'
    if licenses_src.is_dir():
        shutil.copytree(licenses_src, stage / 'licenses')
    return versions, dashboard_src


def _same_file(left, right):
    if not (left.is_file() and right.is_file()):
        return False
    ls, rs = left.stat(), right.stat()
    if os.path.samestat(ls, rs):
        return True
    if ls.st_size != rs.st_size:
        return False
    return left.read_bytes() == right.read_bytes()


def _same_tree_files(left, right):
    left, right = pathlib.Path(left), pathlib.Path(right)
    if left.exists() != right.exists():
        return False
    if not left.exists():
        return True
    if left.is_file() or right.is_file():
        return _same_file(left, right)
    left_map = {p.relative_to(left).as_posix(): p for p in left.rglob('*') if p.is_file()}
    right_map = {p.relative_to(right).as_posix(): p for p in right.rglob('*') if p.is_file()}
    if left_map.keys() != right_map.keys():
        return False
    return all(_same_file(left_map[k], right_map[k]) for k in left_map)


def _can_hot_reload(project, stage, config, bundle):
    if bundle.get('restore') or not (project / 'config/gateway.yaml').is_file():
        return False
    if not (project / 'data/mihomo/generated.yaml').is_file():
        return False
    if not config.get('clash', {}).get('enabled', True):
        return False
    for name in ('gatewayctl', 'versions.json'):
        if not _same_tree_files(stage / name, project / name):
            return False
    for directory in ('gateway', 'bin', 'licenses', 'config/secrets'):
        if not _same_tree_files(stage / directory, project / directory):
            return False
    try:
        current = _config.yaml_load((project / 'config/gateway.yaml').read_text())
        if not isinstance(current, dict):
            return False
        for key in ('network', 'vpn', 'clash', 'usage'):
            if current.get(key) != config.get(key):
                return False
        if (_config.controller_listener(current) != _config.controller_listener(config)
                or current.get('mihomo', {}).get('secret') != config.get('mihomo', {}).get('secret')):
            return False
        if (current.get('subscription', {}).get('enabled', False)
                != config.get('subscription', {}).get('enabled', False)
                or current.get('subscription', {}).get('interval_seconds', 86400)
                != config.get('subscription', {}).get('interval_seconds', 86400)):
            return False
    except Exception:
        return False
    return subprocess.run(['systemctl', 'is-active', '--quiet', 'home-gateway'],
                          capture_output=True, timeout=10).returncode == 0


def seed_geodata(repo, mihomo_data_dir):
    repo = pathlib.Path(repo)
    mihomo_data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    seeded = []
    for name in ('geosite.dat', 'Country.mmdb'):
        destination = mihomo_data_dir / name
        source = repo / 'artifacts' / name
        if not destination.is_file() and source.is_file():
            write_private(destination, source.read_bytes())
            seeded.append(name)
    return seeded


def root_apply(repo, bundle, validate_only=False, project=None):
    global PHASE
    os.umask(0o077)
    project = pathlib.Path(project) if project is not None else _config.PROJECT
    project.mkdir(parents=True, exist_ok=True, mode=0o755)
    repo = pathlib.Path(repo).resolve()
    with tempfile.TemporaryDirectory(prefix='.stage-', dir=project) as temporary:
        stage = pathlib.Path(temporary)
        versions, dashboard_src = stage_from_repo(repo, stage, existing_project=project)
        if bundle.get('version') and bundle['version'] != versions['version']:
            raise ValueError('Deployment version mismatch')
        config = bundle['runtime']
        write_private(stage / 'config/gateway.yaml',
                      _config.yaml_dump(config).encode())
        policy_dir = bundle.get('policy_dir')
        if not isinstance(policy_dir, str) or not policy_dir:
            raise ValueError('Gateway policy directory is required')
        archive = stage / '.policy.tar.gz'
        archive.write_bytes(base64.b64decode(policy_dir, validate=True))
        destination = stage / 'config/policy'
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe_extract(archive, destination)
        archive.unlink(missing_ok=True)
        if not (destination / 'policy.yaml').is_file():
            raise ValueError('Gateway policy directory is missing policy.yaml')
        write_vpn_secrets(stage, bundle)
        private_tree(stage / 'config')

        data = project / 'data'
        data.mkdir(mode=0o700, exist_ok=True)
        restored = []
        selected = None
        candidate_data = stage / 'candidate-data'
        candidate_data.mkdir(mode=0o700)
        for existing_rel in ('subscription/current.yaml', 'subscription/previous.yaml',
                             'mihomo/geoip.dat', 'mihomo/geosite.dat',
                             'mihomo/Country.mmdb', 'mihomo/ASN.mmdb'):
            existing_file = data / existing_rel
            if existing_file.is_file():
                dst = candidate_data / existing_rel
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                link_or_copy_file(existing_file, dst, mode=0o600)

        if bundle.get('restore'):
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(bundle['restore'])), mode='r:gz') as snap:
                allowed = {'data/subscription/current.yaml', 'data/subscription/previous.yaml'}
                allowed.update('data/mihomo/' + name
                               for name in ('geoip.dat', 'geosite.dat', 'Country.mmdb', 'ASN.mmdb'))
                selected = json.load(snap.extractfile('snapshot.json'))['selected']
                for entry in snap.getmembers():
                    if not entry.isfile():
                        raise ValueError('Invalid restore entry')
                    if entry.name in allowed:
                        rel = entry.name.removeprefix('data/')
                        write_private(candidate_data / rel, snap.extractfile(entry).read())
                        restored.append(rel)

        seeded_geo = seed_geodata(repo, candidate_data / 'mihomo')
        for name in seeded_geo:
            rel = f'mihomo/{name}'
            if rel not in restored and not (data / rel).is_file():
                restored.append(rel)

        if config.get('subscription', {}).get('enabled', False):
            cache = candidate_data / 'subscription/current.yaml'
            if not cache.is_file():
                body = _sub.download(config['subscription'],
                                     bootstrap_proxy=bundle.get('bootstrap_proxy'))
                write_private(cache, body)
                restored.append('subscription/current.yaml')
                now_iso = datetime.datetime.now().astimezone().isoformat()
                write_private(candidate_data / 'subscription-status.json', json.dumps({
                    'state': 'success', 'changed': True,
                    'last_attempt': now_iso, 'last_success': now_iso,
                    'sha256': hashlib.sha256(body).hexdigest(),
                }, indent=2).encode())
                restored.append('subscription-status.json')
            subscription_data = _config.yaml_load(cache.read_bytes())
        else:
            subscription_data = None

        PHASE = 'validate'
        old_config_env = os.environ.get('HOME_GATEWAY_CONFIG')
        old_data_env = os.environ.get('HOME_GATEWAY_DATA')
        try:
            os.environ['HOME_GATEWAY_CONFIG'] = str(stage / 'config/gateway.yaml')
            os.environ['HOME_GATEWAY_DATA'] = str(candidate_data)
            sys.path.insert(0, str(stage))
            staged_cfg = importlib.reload(importlib.import_module('gateway.config'))
            generated = staged_cfg.render_mihomo(config, subscription_data)
            if config.get('vpn', {}).get('enabled', True):
                staged_cfg.openconnect_command(config['vpn'], stage / 'config')
        finally:
            if str(stage) in sys.path:
                sys.path.remove(str(stage))
            if old_config_env is None:
                os.environ.pop('HOME_GATEWAY_CONFIG', None)
            else:
                os.environ['HOME_GATEWAY_CONFIG'] = old_config_env
            if old_data_env is None:
                os.environ.pop('HOME_GATEWAY_DATA', None)
            else:
                os.environ['HOME_GATEWAY_DATA'] = old_data_env

        write_private(stage / 'validation.yaml',
                      _config.yaml_dump(generated).encode())
        for required_geo in ('geosite.dat', 'Country.mmdb'):
            if (re_uses_geo(generated, required_geo)
                    and not (candidate_data / 'mihomo' / required_geo).is_file()):
                raise ValueError(f'Missing offline {required_geo}; run `python3 tools/fetch-artifacts.py` first')
        _run_checked([str(stage / 'bin/mihomo'), '-t', '-d', str(candidate_data / 'mihomo'),
                      '-f', str(stage / 'validation.yaml')], project, timeout=60,
                     env=_config.mihomo_env(stage / 'config/policy'))
        existing_ui = data / 'mihomo/ui'
        if (not validate_only and (existing_ui / 'index.html').is_file()
                and _installed_versions_match(project, 'dashboard', 'sha256', versions['dashboard']['sha256'])):
            link_or_copy_tree(existing_ui, stage / 'ui')
        else:
            install_ui(dashboard_src, stage / 'ui')

        if validate_only:
            result = {'state': 'validated', 'version': versions['version'],
                      'running_gateway_unchanged': True}
            print(json.dumps(result))
            return result

        backup = data / 'backups' / ('deploy-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        backup.mkdir(parents=True, mode=0o700)
        managed_dirs = ('gateway', 'bin', 'config', 'licenses')
        managed_files = ('gatewayctl', 'versions.json')
        for directory in managed_dirs:
            if (project / directory).exists():
                link_or_copy_tree(project / directory, backup / directory)
        for filename in managed_files:
            if (project / filename).exists():
                link_or_copy_file(project / filename, backup / filename)
        ui = data / 'mihomo/ui'
        if ui.exists():
            link_or_copy_tree(ui, backup / 'ui')
        for rel in restored:
            if (data / rel).exists():
                target = backup / 'runtime-data' / rel
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                link_or_copy_file(data / rel, target, mode=0o600)

        PHASE = 'apply'
        reloaded_in_place = False
        if _can_hot_reload(project, stage, config, bundle):
            try:
                previous_choices = _sub.selections(config)
                current_mode = _sub.api(config, '/configs').get('mode', config['mihomo'].get('mode', 'rule'))
                policy_target = project / 'config/policy'
                if policy_target.exists():
                    shutil.rmtree(policy_target)
                link_or_copy_tree(stage / 'config/policy', policy_target)
                write_private(project / 'config/gateway.yaml',
                              (stage / 'config/gateway.yaml').read_bytes())
                private_tree(project / 'config')
                for rel in restored:
                    write_private(data / rel, (candidate_data / rel).read_bytes())
                live_policy = _config.validate_policy(
                    _config.yaml_load((policy_target / 'policy.yaml').read_text()),
                    config['policy']['roles'], policy_target,
                )
                live_generated = _config.render_mihomo(config, subscription_data, policy=live_policy)
                live_generated['mode'] = current_mode
                runtime_yaml = data / 'mihomo/generated.yaml'
                write_private(runtime_yaml,
                              _config.yaml_dump(live_generated).encode())
                _sub.api(config, '/configs?force=true', 'PUT', {'path': str(runtime_yaml)})
                _sub.restore_selections(config, previous_choices)
                reloaded_in_place = True
            except Exception:
                # Restore backed-up config/runtime files and fall through to clean full restart
                if (backup / 'config').exists():
                    if (project / 'config').exists():
                        shutil.rmtree(project / 'config')
                    link_or_copy_tree(backup / 'config', project / 'config')
                for rel in restored:
                    saved = backup / 'runtime-data' / rel
                    if saved.exists():
                        write_private(data / rel, saved.read_bytes())
                reloaded_in_place = False

        if not reloaded_in_place:
            subprocess.run(['systemctl', 'stop', 'home-gateway'], capture_output=True, timeout=45)
        try:
            if not reloaded_in_place:
                for filename in managed_files:
                    link_or_copy_file(stage / filename, project / filename)
                for directory in managed_dirs:
                    target = project / directory
                    if target.exists():
                        shutil.rmtree(target)
                    if (stage / directory).exists():
                        link_or_copy_tree(stage / directory, target)
                if ui.exists():
                    shutil.rmtree(ui)
                ui.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                link_or_copy_tree(stage / 'ui', ui)
                for rel in restored:
                    write_private(data / rel, (candidate_data / rel).read_bytes())

                install_systemd_units(project, config)
                subprocess.run(['systemctl', 'reset-failed', 'home-gateway-base', 'home-gateway'],
                               capture_output=True, timeout=20)
                _run_checked(['systemctl', 'restart', 'home-gateway-base'], project)
                _run_checked(['systemctl', 'start', 'home-gateway'], project)

                status_file = _config.RUN / 'status.json'
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if status_file.exists() and time.time() - status_file.stat().st_mtime < 3:
                        live = _config.read_json(status_file) or {}
                        proxy_ready = not config.get('clash', {}).get('enabled', True) or live.get('transparent_proxy')
                        vpn_ready = not config.get('vpn', {}).get('enabled', True) or live.get('vpn_connected')
                        if proxy_ready and vpn_ready:
                            break
                    time.sleep(0.25)
                else:
                    raise RuntimeError('Gateway did not become healthy after deployment')

                if selected is not None:
                    _sub.restore_selections(config, selected)
                if config.get('subscription', {}).get('enabled', False):
                    _run_checked(['systemctl', 'start', 'home-gateway-subscription.timer'], project)
        except Exception:
            PHASE = 'rollback'
            subprocess.run(['systemctl', 'stop', 'home-gateway'], capture_output=True, timeout=45)
            if not (backup / 'gateway').exists():
                raise RuntimeError('Initial deployment failed; inspect data/deployment-error.log') from None
            for filename in managed_files:
                if (backup / filename).exists():
                    link_or_copy_file(backup / filename, project / filename)
            for directory in managed_dirs:
                target = project / directory
                if target.exists():
                    shutil.rmtree(target)
                if (backup / directory).exists():
                    link_or_copy_tree(backup / directory, target)
            if ui.exists():
                shutil.rmtree(ui)
            if (backup / 'ui').exists():
                link_or_copy_tree(backup / 'ui', ui)
            for rel in restored:
                saved = backup / 'runtime-data' / rel
                if saved.exists():
                    write_private(data / rel, saved.read_bytes())
                else:
                    (data / rel).unlink(missing_ok=True)
            prev_cfg = _config.yaml_load((project / 'config/gateway.yaml').read_text())
            install_systemd_units(project, prev_cfg)
            subprocess.run(['systemctl', 'reset-failed', 'home-gateway-base', 'home-gateway'],
                           capture_output=True, timeout=20)
            _run_checked(['systemctl', 'restart', 'home-gateway-base', 'home-gateway'], project)
            raise RuntimeError('Deployment failed; the previous release was restored') from None

        prune_backups(data / 'backups')

        receipt = {'state': 'success', 'version': versions['version'],
                   'mode': 'hot-reload' if reloaded_in_place else 'restart',
                   'backup': str(backup),
                   'updated_at': datetime.datetime.now().astimezone().isoformat()}
        write_private(data / 'deployment.json', (json.dumps(receipt, indent=2) + '\n').encode())
        (data / 'deployment-error.log').unlink(missing_ok=True)
        print(json.dumps(receipt))
        return receipt


def re_uses_geo(generated_config, filename):
    rules_blob = json.dumps(generated_config.get('rules', []))
    if filename == 'geosite.dat':
        return 'GEOSITE,' in rules_blob.upper()
    if filename == 'Country.mmdb':
        return 'GEOIP,' in rules_blob.upper() and not generated_config.get('geodata-mode')
    return False


def root_snapshot(project=None):
    project = pathlib.Path(project) if project is not None else _config.PROJECT
    config = _config.load_config(project / 'config/gateway.yaml')
    choices = _sub.selections(config)
    names = ['config/gateway.yaml', 'config/secrets/vpn-password', 'config/secrets/vpn-token',
             'versions.json', 'data/subscription/current.yaml', 'data/subscription/previous.yaml']
    names += ['data/mihomo/' + name for name in ('geoip.dat', 'geosite.dat', 'Country.mmdb', 'ASN.mmdb')]
    policy = project / 'config/policy'
    if policy.is_dir():
        for path in sorted(policy.rglob('*')):
            if path.is_symlink():
                raise RuntimeError('Policy state must not contain symlinks')
            if path.is_file():
                names.append(path.relative_to(project).as_posix())
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for name in names:
            path = project / name
            if path.is_file():
                archive.add(path, arcname=name, recursive=False)
        body = json.dumps({'format': 1, 'created_at': time.time(), 'selected': choices}).encode()
        entry = tarfile.TarInfo('snapshot.json')
        entry.size, entry.mode = len(body), 0o600
        archive.addfile(entry, io.BytesIO(body))
    return stream.getvalue()


def ensure_sudo():
    if subprocess.run(['sudo', '-v']).returncode:
        raise RuntimeError('Administrative authentication failed')


def run_prepare(repo, config_path=None, apply=False):
    if os.geteuid() == 0:
        raise RuntimeError("Run './gatewayctl prepare' as your normal user, not via sudo")
    config = load_deployment(config_path)
    ensure_sudo()
    script = pathlib.Path(repo).resolve() / 'gateway/prepare.py'
    cmd = ['sudo', '-n', '/usr/bin/python3', str(script)] + (['--apply'] if apply else [])
    result = subprocess.run(cmd, input=json.dumps(host_inputs(config)).encode(),
                            capture_output=True, timeout=600)
    try:
        report = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f'Host preparation failed before producing a report (exit {result.returncode})') from None
    if not isinstance(report, dict) or 'ready' not in report or 'blockers' not in report:
        raise RuntimeError('Invalid host preparation report')
    if result.returncode and not report['blockers']:
        report['blockers'].append('Host preparation did not complete')
        report['supported'] = report['ready'] = False
    return report


def run_deploy(repo, config_path=None, validate_only=False, restore_path=None, bootstrap_proxy=None):
    if os.geteuid() == 0:
        raise RuntimeError("Run './gatewayctl deploy' as your normal user, not via sudo")
    repo = pathlib.Path(repo).resolve()
    config = load_deployment(config_path)
    report = run_prepare(repo, config_path=config_path, apply=False)
    if not report['ready']:
        print(json.dumps(report, indent=2))
        raise RuntimeError("Host is not ready; run './gatewayctl prepare --apply' after resolving blockers")
    bundle = materialize(config)
    if restore_path:
        bundle['restore'] = base64.b64encode(
            decrypt_snapshot(pathlib.Path(restore_path).expanduser())
        ).decode()
    if bootstrap_proxy:
        bundle['bootstrap_proxy'] = bootstrap_proxy
    versions = json.loads((repo / 'versions.json').read_text())
    bundle['version'] = versions['version']
    ensure_sudo()
    cmd = ['sudo', '-n', '/usr/bin/python3', str(repo / 'gateway/deploy.py'),
           '--root-apply', '--repo', str(repo)]
    if validate_only:
        cmd.append('--validate-only')
    result = subprocess.run(cmd, input=json.dumps(bundle).encode(), capture_output=True, timeout=420)
    if result.returncode:
        detail = result.stderr.decode(errors='replace').strip()
        raise RuntimeError(f'Deployment transaction failed: {detail or result.returncode}')
    print(result.stdout.decode().strip())
    return 0


def run_backup(repo, file_path=None, verify_path=None, recipients=None):
    if verify_path:
        metadata, count = inspect_snapshot(decrypt_snapshot(pathlib.Path(verify_path).expanduser()))
        print(json.dumps({'verified': True, 'files': count, 'selected_groups': len(metadata['selected'])}))
        return 0
    if os.geteuid() == 0:
        raise RuntimeError("Run './gatewayctl backup' as your normal user, not via sudo")
    ensure_sudo()
    installed_script = _config.PROJECT / 'gateway/deploy.py'
    script = installed_script if installed_script.is_file() else pathlib.Path(repo).resolve() / 'gateway/deploy.py'
    result = subprocess.run(['sudo', '-n', '/usr/bin/python3', str(script), '--root-snapshot'],
                            capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError('Snapshot extraction failed; ensure the gateway controller is running')
    body = result.stdout
    inspect_snapshot(body)
    store = pathlib.Path(os.environ.get('PASSWORD_STORE_DIR', '~/.password-store')).expanduser()
    target_recipients = recipients or (store / '.gpg-id').read_text().splitlines()
    gpg_cmd = ['gpg', '--batch', '--trust-model', 'always', '--encrypt']
    for recipient in target_recipients:
        if recipient.strip():
            gpg_cmd += ['--recipient', recipient.strip()]
    encrypted = subprocess.run(gpg_cmd, input=body, capture_output=True, timeout=60)
    if encrypted.returncode:
        raise RuntimeError('Backup encryption failed; check the recipients in your password store')
    output = (pathlib.Path(file_path).expanduser() if file_path
              else pathlib.Path.home() / '.local/state/home-gateway/backups'
              / ('gateway-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '.tar.gz.gpg'))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('xb') as stream:
        stream.write(encrypted.stdout)
    output.chmod(0o600)
    print(json.dumps({'encrypted_backup': str(output), 'verified': True}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--root-apply', action='store_true')
    group.add_argument('--root-snapshot', action='store_true')
    parser.add_argument('--repo')
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error('Internal root transaction requires root')
    if args.root_snapshot:
        sys.stdout.buffer.write(root_snapshot())
        return 0
    bundle = json.load(sys.stdin)
    root_apply(args.repo, bundle, validate_only=args.validate_only)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps({'state': 'failed', 'phase': PHASE, 'error': type(error).__name__}),
              file=sys.stderr)
        raise SystemExit(1)
