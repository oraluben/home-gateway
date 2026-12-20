"""Snapshot durable state without copying a live database or any logs."""
import importlib
import io
import json
import pathlib
import sys
import tarfile
import time

PROJECT = pathlib.Path('/opt/home-gateway')
sys.path.insert(0, str(PROJECT))
updater = importlib.import_module('update-subscription')
config = updater.load_config()
choices = updater.selections(config)
names = ['config/gateway.yaml', 'config/secrets/vpn-password', 'config/secrets/vpn-token', 'versions.json',
         'data/subscription/current.yaml', 'data/subscription/previous.yaml']
names += ['data/mihomo/' + name for name in ('geoip.dat', 'geosite.dat', 'Country.mmdb', 'ASN.mmdb')]
policy = PROJECT / 'config/policy'
if policy.is_dir():
    for path in sorted(policy.rglob('*')):
        if path.is_symlink():
            raise RuntimeError('Policy state must not contain symlinks')
        if path.is_file():
            names.append(path.relative_to(PROJECT).as_posix())
stream = io.BytesIO()
with tarfile.open(fileobj=stream, mode='w:gz') as archive:
    for name in names:
        path = PROJECT / name
        if path.is_file():
            archive.add(path, arcname=name, recursive=False)
    body = json.dumps({'format': 1, 'created_at': time.time(), 'selected': choices}).encode()
    entry = tarfile.TarInfo('snapshot.json')
    entry.size, entry.mode = len(body), 0o600
    archive.addfile(entry, io.BytesIO(body))
sys.stdout.buffer.write(stream.getvalue())
