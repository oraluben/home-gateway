#!/usr/bin/python3
"""Download public, checksum-verified gateway artifacts for offline deployment."""
import argparse
import gzip
import hashlib
import json
import pathlib
import re
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIN_GEODATA_BYTES = 100 * 1024
MAX_GEODATA_BYTES = 64 * 1024 * 1024


def fetch(url, proxy=None):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({'https': proxy, 'http': proxy} if proxy else {})
    )
    with opener.open(url, timeout=60) as response:
        return response.read()


def ensure_pinned(path, entry, proxy=None):
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == entry['sha256']:
        return
    body = fetch(entry['url'], proxy)
    if hashlib.sha256(body).hexdigest() != entry['sha256']:
        raise ValueError(f'Artifact checksum mismatch: {path.name}')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def parse_sha256sum(body):
    text = body.decode('utf-8', errors='replace').strip()
    match = re.match(r'^([0-9a-fA-F]{64})\b', text)
    if not match:
        raise ValueError('Invalid upstream sha256sum format')
    return match.group(1).lower()


def ensure_geodata(path, entry, proxy=None, refresh=False):
    if not refresh and path.is_file() and MIN_GEODATA_BYTES <= path.stat().st_size <= MAX_GEODATA_BYTES:
        return
    expected = parse_sha256sum(fetch(entry['sha256_url'], proxy))
    body = fetch(entry['url'], proxy)
    if not (MIN_GEODATA_BYTES <= len(body) <= MAX_GEODATA_BYTES):
        raise ValueError(f'Geodata size out of bounds: {path.name}')
    if hashlib.sha256(body).hexdigest() != expected:
        raise ValueError(f'Geodata checksum mismatch: {path.name}')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_bytes(body)
    temporary.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy', help='Optional HTTP(S) proxy URL for bootstrapping downloads')
    parser.add_argument('--refresh-geodata', action='store_true', help='Re-download geosite.dat and Country.mmdb')
    args = parser.parse_args(argv)
    versions = json.loads((ROOT / 'versions.json').read_text())
    artifacts = ROOT / 'artifacts'
    ensure_pinned(artifacts / 'mihomo.gz', versions['mihomo'], args.proxy)
    binary = gzip.decompress((artifacts / 'mihomo.gz').read_bytes())
    if hashlib.sha256(binary).hexdigest() != versions['mihomo']['binary_sha256']:
        raise ValueError('Mihomo binary checksum mismatch')
    mihomo_path = artifacts / 'mihomo'
    mihomo_path.write_bytes(binary)
    mihomo_path.chmod(0o755)
    ensure_pinned(artifacts / 'dashboard.tgz', versions['dashboard'], args.proxy)
    for filename, entry in versions.get('geodata', {}).items():
        ensure_geodata(artifacts / filename, entry, args.proxy, refresh=args.refresh_geodata)
    licenses = artifacts / 'licenses'
    licenses.mkdir(parents=True, exist_ok=True)
    for name in ('mihomo', 'dashboard'):
        license_path = licenses / f'{name}-LICENSE'
        if not license_path.is_file():
            license_path.write_bytes(fetch(versions[name]['license_url'], args.proxy))
    (licenses / 'NOTICE').write_bytes((ROOT / 'THIRD_PARTY.md').read_bytes())
    print('Versioned artifacts verified: ' + versions['version'])


if __name__ == '__main__':
    main()
