#!/usr/bin/env python3
"""Appliance-local diagnostics and component controls; no pass or operator files."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import ipaddress
import pathlib
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from network import proxy_routing_status, TAILSCALE_INTERFACE
from topology import Topology, component_enabled
from runtime import DATA, load_config
from ingress import direct_socks_listener

ACTIONS = ('status', 'check', 'logs-vpn', 'logs-clash', 'retry-vpn', 'retry-clash', 'stop-vpn', 'stop-clash',
           'usage', 'usage-status', 'logs-usage', 'retry-usage', 'stop-usage')


def read_json(name):
    try:
        return json.loads((DATA / name).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def command(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=10)


def direct_socks_status(config):
    listener = direct_socks_listener(config)
    if listener is None:
        return {'enabled': False}
    address = ipaddress.IPv4Address(listener['listen']).packed[::-1].hex().upper()
    endpoint = address + ':' + format(listener['port'], '04X')
    sockets = {}
    for protocol, state in (('tcp', '0A'), ('udp', '07')):
        try:
            rows = pathlib.Path('/proc/net/' + protocol).read_text().splitlines()[1:]
            sockets[protocol] = any(len(fields := row.split()) > 3 and fields[1].upper() == endpoint
                                    and fields[3] == state for row in rows)
        except OSError:
            sockets[protocol] = False
    return {'enabled': True, 'host': listener['listen'], 'port': listener['port'],
            'tcp_listening': sockets['tcp'], 'udp_listening': sockets['udp'],
            'ready': all(sockets.values())}


def usage_status():
    value = read_json('usage-status.json') or {'state': 'missing'}
    supervisor = read_json('status.json') or {}
    component = supervisor.get('components', {}).get('usage') or {}
    age = (int(time.time() * 1000) - value['updated_ms']) / 1000 if value.get('updated_ms') else None
    fresh = age is not None and -5 <= age < 15
    value = {**value, 'age_seconds': round(age, 1) if age is not None else None,
             'fresh': fresh, 'component': component,
             'ready': fresh and value['state'] == 'running' and value.get('pid') == component.get('pid')}
    value['database_bytes'] = sum((DATA / name).stat().st_size for name in
                                   ('usage.sqlite3', 'usage.sqlite3-wal') if (DATA / name).exists())
    return value


def print_usage_status(value):
    print(f"Usage: {value['state']}; mode: {value.get('mode', 'sampling')}; "
          f"history gaps: {value.get('history_gaps', 0)}; {'fresh' if value['fresh'] else 'stale or missing'}; "
          f"last commit: {value.get('last_commit_ms')}; database bytes: {value['database_bytes']}")
    if value.get('error'):
        print('Collector error: ' + value['error'] + '; use logs-usage / retry-usage')


def status():
    config = load_config()
    topology = Topology.parse(config['network'])
    controller = read_json('status.json')
    path = DATA / 'status.json'
    age = round(time.time() - path.stat().st_mtime, 1) if path.exists() else None
    routing = proxy_routing_status()
    forwarding = pathlib.Path('/proc/sys/net/ipv4/ip_forward').read_text().strip() == '1'
    interfaces = list(dict.fromkeys(['all', topology.lan.interface, topology.wan.interface]))
    remote_exit = topology.tailscale_exit
    if remote_exit:
        interfaces.append(TAILSCALE_INTERFACE)
    source_marks = {}
    for interface in interfaces:
        path = pathlib.Path('/proc/sys/net/ipv4/conf/' + interface + '/src_valid_mark')
        source_marks[interface] = int(path.read_text()) if path.exists() else None
    source_validation = {'ready': all(value == 0 for value in source_marks.values()), 'src_valid_mark': source_marks}
    proxy_rules = command(['nft', 'list', 'table', 'inet', 'home_gateway_proxy']).returncode == 0
    base_rules = command(['nft', 'list', 'table', 'inet', 'home_gateway_base']).returncode == 0
    receipt = read_json('deployment.json') or {}
    addresses = command(['ip', '-j', '-4', 'address', 'show', 'dev', topology.lan.interface])
    network_policy = read_json('network-status.json') or {}
    network_path = DATA / 'network-status.json'
    network_age = round(time.time() - network_path.stat().st_mtime, 1) if network_path.exists() else None
    subscription = read_json('subscription-status.json') or {}
    route_policy = read_json('tailscale-policy-status.json') if remote_exit else None
    route_path = DATA / 'tailscale-policy-status.json'
    route_age = round(time.time() - route_path.stat().st_mtime, 1) if remote_exit and route_path.exists() else None
    # Subscription URLs, configuration, passwords and controller keys are never returned.
    return {'version': receipt.get('version'), 'container': 'running',
            'mihomo_build': {key: receipt.get('mihomo', {}).get(key) for key in ('version', 'binary_sha256', 'features', 'source')},
            'addresses': json.loads(addresses.stdout) if addresses.returncode == 0 else [],
            'network': {'mode': topology.mode, 'lan_interface': topology.lan.interface,
                        'wan_interface': topology.wan.interface},
            'network_policy': {**network_policy, 'age_seconds': network_age,
                               'fresh': network_age is not None and -5 <= network_age < 20},
            'controller': controller, 'status_age_seconds': age,
            'supervisor_status_fresh': age is not None and -5 <= age < 10,
            'proxy_routing': routing, 'proxy_rules_present': proxy_rules,
            'base_rules_present': base_rules, 'forwarding_enabled': forwarding,
            'source_validation': source_validation,
            'direct_socks': direct_socks_status(config),
            'tailscale_exit': {'configured': remote_exit, 'ipv4_only': True,
                              'interface_present': pathlib.Path('/sys/class/net/' + TAILSCALE_INTERFACE).exists(),
                              'route_policy': route_policy, 'route_policy_age_seconds': route_age,
                              'route_policy_fresh': route_age is not None and -5 <= route_age < 20},
            'dns_policy': read_json('dns-status.json'),
            'usage': usage_status(),
            'subscription': {key: subscription[key] for key in ('state', 'last_attempt', 'last_success', 'error', 'nodes', 'groups', 'rules') if key in subscription}}


def print_status(value):
    controller = value.get('controller') or {}
    print(f'Gateway: {value.get("version") or "unknown version"}; supervisor status: '
          + ('fresh' if value['supervisor_status_fresh'] else 'missing or stale'))
    for name in ('vpn', 'clash'):
        item = controller.get('components', {}).get(name)
        if item is None:
            print(f'{name}: disabled')
            continue
        state = item['state']
        if name == 'vpn' and state == 'running':
            state = 'connected' if controller.get('vpn_connected') else 'connecting'
        delay = item.get('retry_in_seconds')
        waiting = f'; retry in {delay}s' if delay is not None else ''
        print(f'{name}: {state}; attempts {item["attempts"]}/{item["max_attempts"]}{waiting}')
    proxy = bool(controller.get('transparent_proxy') and value['proxy_routing']['ready'] and value['proxy_rules_present']
                 and value['source_validation']['ready'])
    print('Transparent proxy: ' + ('ready' if proxy else 'inactive or incomplete'))
    if not value['source_validation']['ready']:
        print('Source validation: src_valid_mark conflicts with transparent routing; inspect host services')
    print('Base forwarding: ' + ('ready' if value['forwarding_enabled'] and value['base_rules_present'] else 'incomplete'))
    direct = value.get('direct_socks') or {}
    if direct.get('enabled'):
        print(f'Direct SOCKS: {direct["host"]}:{direct["port"]}; '
              + ('TCP/UDP ready' if direct['ready'] else 'listener incomplete'))
    host_policy = value.get('network_policy') or {}
    print('Host network policy: ' + ('ready' if host_policy.get('fresh') and host_policy.get('state') == 'ready' else 'stale or failed'))
    if value.get('tailscale_exit', {}).get('configured'):
        print('Tailscale ingress: IPv4 enabled; IPv6 rejected; use tailscale-status to check advertisement/approval')
        policy = value['tailscale_exit'].get('route_policy') or {}
        print(f'Tailscale VPN routes: {policy.get("state", "missing")}; {policy.get("prefix_count", 0)} prefixes; '
              + ('fresh' if value['tailscale_exit'].get('route_policy_fresh') else 'stale'))
    dns = value.get('dns_policy') or {}
    print('Corporate DNS: ' + ('active' if dns.get('vpn_dns_active') else 'inactive')
          + (f'; error: {dns["error"]}' if dns.get('error') else ''))
    subscription = value.get('subscription') or {}
    print(f'Subscription: {subscription.get("state", "unknown")}; last success: {subscription.get("last_success", "unknown")}')
    if value.get('usage'):
        print_usage_status(value['usage'])


def http_check(label, url, proxy=False):
    args = ['curl', '-4', '--silent', '--show-error', '--connect-timeout', '5', '--max-time', '12',
            '--output', '/dev/null', '--write-out', '%{http_code}', '--noproxy', '' if proxy else '*']
    if proxy:
        args += ['--proxy', 'http://127.0.0.1:7897']
    try:
        result = subprocess.run(args + [url], capture_output=True, text=True, timeout=15)
        code = int(result.stdout) if result.stdout.isdecimal() else 0
        # A protected corporate site may legitimately return 401/403. A TLS HTTP
        # response proves reachability; application login is a separate step.
        reachable = result.returncode == 0 and 100 <= code < 500
        return {'name': label, 'reachable': reachable, 'http_status': code, 'exit': result.returncode}
    except (OSError, subprocess.TimeoutExpired):
        return {'name': label, 'reachable': False, 'http_status': 0, 'error': 'check could not complete'}


def checks(corporate_url=None):
    config = load_config()
    targets = [('direct_web', 'https://www.baidu.com', False)]
    if component_enabled(config, 'clash'):
        targets.append(('proxy_web', 'https://www.google.com/generate_204', True))
    corporate_url = corporate_url or config.get('diagnostics', {}).get('corporate_url')
    if corporate_url:
        targets.append(('corporate_web', corporate_url, False))
    with ThreadPoolExecutor(max_workers=len(targets)) as executor:
        return list(executor.map(lambda target: http_check(*target), targets))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='status', choices=ACTIONS)
    parser.add_argument('--json', action='store_true', help='Machine-readable status or checks')
    parser.add_argument('--lines', type=int, default=60, help='Log lines (1 to 500)')
    parser.add_argument('--corporate-url', help='Optional internal HTTPS address for a reachability check')
    parser.add_argument('--since', default='1h', help='Usage window, e.g. 15m, 1h or 2d')
    parser.add_argument('--group-by', choices=('host', 'outbound', 'protocol', 'source', 'time'), default='host')
    parser.add_argument('--proxy-only', action='store_true', help='Filter attributed rows to proxy outbounds')
    parser.add_argument('--limit', type=int, default=20, help='Usage result rows (1 to 500)')
    parser.add_argument('--bucket-seconds', type=int, choices=(1, 60, 3600), default=60, help='Time grouping size')
    args = parser.parse_args(argv)
    if not 1 <= args.lines <= 500:
        parser.error('--lines must be between 1 and 500')
    if args.action == 'usage-status':
        value = usage_status()
        print(json.dumps(value, indent=2)) if args.json else print_usage_status(value)
        return 0 if value['ready'] else 1
    if args.action == 'usage':
        from usage import report, print_report
        try:
            value = report(DATA / 'usage.sqlite3', since=args.since, group_by=args.group_by,
                           proxy_only=args.proxy_only, limit=args.limit, bucket_seconds=args.bucket_seconds)
        except ValueError as error:
            parser.error(str(error))
        except sqlite3.Error:
            print('Usage database unavailable; inspect gatewayctl usage-status / logs-usage.', file=sys.stderr)
            return 1
        print(json.dumps(value, indent=2, ensure_ascii=False)) if args.json else print_report(value)
        return 0
    if args.action in ('status', 'check'):
        value = status()
        if args.action == 'check':
            value['checks'] = checks(args.corporate_url)
        if args.json:
            print(json.dumps(value, indent=2))
        else:
            print_status(value)
            for check in value.get('checks', []):
                print(f'{check["name"]}: {"reachable" if check["reachable"] else "FAILED"}; HTTP {check["http_status"]}')
            if args.action == 'check' and not any(check['name'] == 'corporate_web' for check in value['checks']):
                print('Corporate reachability: no URL configured; use --corporate-url or diagnostics.corporate_url')
        if not value['supervisor_status_fresh'] or not value['base_rules_present'] or not value['forwarding_enabled']:
            return 1
        host_policy = value.get('network_policy') or {}
        if not host_policy.get('fresh') or host_policy.get('state') != 'ready':
            return 1
        direct = value.get('direct_socks') or {}
        if direct.get('enabled') and not direct.get('ready'):
            return 1
        controller = value['controller'] or {}
        if 'vpn' in controller.get('components', {}) and not controller.get('vpn_connected'):
            return 1
        dns = value.get('dns_policy') or {}
        exit_config = value.get('tailscale_exit') or {}
        if exit_config.get('configured') and (not exit_config.get('route_policy_fresh')
                or (exit_config.get('route_policy') or {}).get('state') != 'ready'):
            return 1
        if controller.get('vpn_connected') and (not dns.get('vpn_dns_active') or dns.get('error')):
            return 1
        if 'clash' in controller.get('components', {}) and not (controller.get('transparent_proxy') and value['proxy_routing']['ready'] and value['proxy_rules_present'] and value['source_validation']['ready']):
            return 1
        return 0 if all(check['reachable'] for check in value.get('checks', [])) else 1
    if args.action.startswith('logs-'):
        path = DATA / 'logs' / (args.action.removeprefix('logs-') + '.log')
        if not path.exists():
            print('No log file yet')
            return 0
        with path.open(errors='replace') as stream:
            print(''.join(deque(stream, maxlen=args.lines)), end='')
        return 0
    (DATA / args.action).touch(mode=0o600)
    print(args.action + ' requested; use gatewayctl status to inspect the result')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print('Gateway diagnostic failed; inspect gatewayctl logs-system for service errors.', file=sys.stderr)
        raise SystemExit(1)
