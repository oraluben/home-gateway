"""Inspect and initialize a native Ubuntu gateway host. Standard library only."""
import argparse
import ipaddress
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

SYSCTL = pathlib.Path('/etc/sysctl.d/90-home-gateway.conf')
BACKUP = pathlib.Path('/var/lib/home-gateway/host-before')
NO_REBOOT_CONF = pathlib.Path('/etc/apt/apt.conf.d/90-home-gateway-no-reboot')
NO_REBOOT_BODY = 'Unattended-Upgrade::Automatic-Reboot "false";\n'
SLEEP_TARGETS = ('sleep.target', 'suspend.target', 'hibernate.target', 'hybrid-sleep.target')

TAILSCALE_DROPIN = pathlib.Path('/etc/systemd/system/tailscaled.service.d/home-gateway.conf')
TAILSCALE_SYSCTL = pathlib.Path('/etc/sysctl.d/91-home-gateway-tailscale.conf')
TAILSCALE_SYSCTL_BODY = 'net.ipv4.conf.all.src_valid_mark=0\n'
TAILSCALE_SERVICE_BODY = '''[Unit]
After=systemd-sysctl.service
StartLimitIntervalSec=300
StartLimitBurst=4

[Service]
Environment=TS_DEBUG_FIREWALL_MODE=nftables
BindReadOnlyPaths=/proc/sys/net/ipv4/conf/all/src_valid_mark
Restart=on-failure
RestartSec=15s
'''

UPLINK_RA = '[Network]\nLinkLocalAddressing=ipv6\nIPv6AcceptRA=yes\n\n[IPv6AcceptRA]\nUseDNS=no\nUseDomains=no\nDHCPv6Client=no\n'
APT = ['apt-get', '-o', 'Acquire::Retries=2', '-o', 'Acquire::http::Timeout=20',
       '-o', 'Acquire::https::Timeout=20']
TAILSCALE_MARK_MASK = 0xff0000


def command(args, timeout=20):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, 'LC_ALL': 'C', 'DEBIAN_FRONTEND': 'noninteractive'})


def run(args, timeout=240):
    result = command(args, timeout)
    if result.returncode:
        raise RuntimeError('Host operation failed: ' + args[0] + ' (exit ' + str(result.returncode) + ')')
    return result.stdout


def read(path, default=''):
    path = pathlib.Path(path)
    return path.read_text() if path.exists() else default


def settings(value):
    interface = value['interface']
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface):
        raise ValueError('Invalid network interface name')
    vpn_interface = value.get('vpn_interface', 'vpn0')
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', vpn_interface):
        raise ValueError('Invalid VPN interface name')
    address = ipaddress.IPv4Interface(value['network']['address'])
    gateway = ipaddress.IPv4Address(value['network']['gateway'])
    if gateway not in address.network or gateway == address.ip:
        raise ValueError('Upstream gateway must be a different address on the LAN')
    host, separator, port = value['controller'].rpartition(':')
    controller = ipaddress.IPv4Address(host)
    allowed_controllers = (address.ip, ipaddress.IPv4Address('127.0.0.1'), ipaddress.IPv4Address('0.0.0.0'))
    if not separator or not 1 <= int(port) <= 65535 or controller not in allowed_controllers:
        raise ValueError('Controller must bind to the target LAN address, 127.0.0.1, or 0.0.0.0')
    return interface, vpn_interface, address, gateway, (str(controller), int(port))


def networkd_ra(interface):
    if not shutil.which('networkctl'):
        return None
    result = command(['networkctl', 'status', '--json=short', interface])
    if result.returncode:
        return None
    try:
        state = json.loads(result.stdout)
        network_file = pathlib.Path(state.get('NetworkFile', ''))
        if not network_file.is_absolute() or not re.fullmatch(r'[a-zA-Z0-9_.:-]+\.network', network_file.name):
            return None
        path = pathlib.Path('/etc/systemd/network') / (network_file.name + '.d') / '90-home-gateway-uplink-ra.conf'
        return {'path': path, 'loaded': str(path) in state.get('NetworkFileDropins', [])}
    except (ValueError, TypeError, AttributeError):
        return None


def sysctls(interface, tailscale_exit=False, networkd=False):
    values = {'net/ipv4/ip_forward': '1',
              'net/ipv4/conf/all/send_redirects': '0',
              'net/ipv4/conf/default/send_redirects': '0',
              f'net/ipv4/conf/{interface}/send_redirects': '0',
              'net/ipv4/conf/all/rp_filter': '0',
              'net/ipv4/conf/default/rp_filter': '0',
              f'net/ipv4/conf/{interface}/rp_filter': '0',
              'net/ipv4/conf/all/src_valid_mark': '0',
              'net/ipv4/conf/default/src_valid_mark': '0',
              f'net/ipv4/conf/{interface}/src_valid_mark': '0'}
    if tailscale_exit:
        values['net/ipv6/conf/all/forwarding'] = '1'
        if not networkd:
            values[f'net/ipv6/conf/{interface}/accept_ra'] = '2'
    return values


def sysctl_text(interface, tailscale_exit=False, networkd=False):
    return ''.join(key + '=' + value + '\n' for key, value in sysctls(interface, tailscale_exit, networkd).items())


def _only_tailscale_mark_bits(expressions):
    """Ensure mangle expressions only read/write bits inside Tailscale's 0xff0000 mask."""
    saw_mangle = False
    for expr in expressions:
        if 'counter' in expr:
            continue
        if 'mangle' in expr:
            saw_mangle = True
            value = expr['mangle'].get('value')
            if not isinstance(value, dict) or '&' not in value:
                return False
            operands = value['&']
            masks = [op for op in operands if isinstance(op, int)]
            if not masks or any(mask & ~TAILSCALE_MARK_MASK for mask in masks):
                return False
        elif 'match' not in expr:
            return False
    return saw_mangle


def managed_tailscale_table(family, name):
    """Structural check: allow unpinned Tailscale nftables tables without mark/priority conflicts."""
    if family not in ('ip', 'ip6') or name not in ('filter', 'nat', 'mangle'):
        return False
    if not shutil.which('tailscale'):
        return False
    environment = command(['systemctl', 'show', '-p', 'Environment', '--value', 'tailscaled'])
    if environment.returncode or 'TS_DEBUG_FIREWALL_MODE=nftables' not in environment.stdout.split():
        return False
    table = command(['nft', '-j', 'list', 'table', family, name])
    if table.returncode:
        return False
    try:
        hooks = ({'INPUT': ('input', 0), 'FORWARD': ('forward', 0)} if name == 'filter'
                 else {'POSTROUTING': ('postrouting', 100)} if name == 'nat'
                 else {'PREROUTING': ('prerouting', -150), 'OUTPUT': ('output', -150)})
        for item in json.loads(table.stdout).get('nftables', []):
            if set(item) & {'metainfo', 'table'}:
                continue
            chain = item.get('chain')
            if chain is not None:
                cname = chain.get('name', '')
                if cname in hooks:
                    hook, priority = hooks[cname]
                    if (chain.get('hook'), chain.get('prio'), chain.get('policy')) != (hook, priority, 'accept'):
                        return False
                elif not cname.startswith('ts-') or 'hook' in chain:
                    return False
            elif 'rule' in item:
                rule = item['rule']
                cname = rule.get('chain', '')
                if cname in hooks:
                    expressions = [e for e in rule.get('expr', []) if 'counter' not in e]
                    if name == 'mangle':
                        if not _only_tailscale_mark_bits(expressions):
                            return False
                    else:
                        if (len(expressions) != 1 or 'jump' not in expressions[0]
                                or not expressions[0]['jump'].get('target', '').startswith('ts-')):
                            return False
                elif not cname.startswith('ts-'):
                    return False
            else:
                return False
        return True
    except (ValueError, TypeError, KeyError):
        return False


def workload_firewall_tables():
    if not shutil.which('docker'):
        return set()
    return {('ip', 'filter'), ('ip', 'nat'), ('ip6', 'filter'), ('ip6', 'nat')}


def sleep_targets_masked():
    result = command(['systemctl', 'show', '-p', 'LoadState', '--value', *SLEEP_TARGETS])
    if result.returncode:
        return False
    states = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return len(states) == len(SLEEP_TARGETS) and all(state == 'masked' for state in states)


def check_secondary_interface_loops(interface, vpn_interface, address, blockers):
    all_links = command(['ip', '-j', '-4', 'address', 'show'])
    if all_links.returncode == 0 and all_links.stdout.strip():
        for entry in json.loads(all_links.stdout):
            ifname = entry.get('ifname', '')
            if ifname in (interface, 'lo', vpn_interface):
                continue
            for info in entry.get('addr_info', []):
                local = info.get('local')
                if local and ipaddress.IPv4Address(local) in address.network:
                    blockers.append(f'Secondary interface {ifname} shares upstream subnet {address.network}; '
                                    'avoid duplicate upstream links')
    if shutil.which('resolvectl'):
        dns_out = command(['resolvectl', 'dns'])
        if dns_out.returncode == 0:
            for line in dns_out.stdout.splitlines():
                match = re.match(r'^Link\s+\d+\s+\(([^)]+)\):\s*(.*)$', line.strip())
                if not match:
                    continue
                link_name, servers = match.group(1), match.group(2).strip()
                if servers and link_name not in (interface, vpn_interface, 'tailscale0'):
                    blockers.append(f'Secondary interface {link_name} registers DNS in systemd-resolved; '
                                    'set ignore-auto-dns on non-uplink links to prevent DNS loops')


def inspect(value):
    interface, vpn_interface, address, gateway, controller = settings(value)
    blockers, changes = [], []
    release = dict(line.split('=', 1) for line in read('/etc/os-release').splitlines() if '=' in line)
    if release.get('ID', '').strip('"') != 'ubuntu' or release.get('VERSION_ID', '').strip('"') not in ('24.04', '26.04'):
        blockers.append('Supported target: Ubuntu 24.04 or 26.04 amd64')
    if command(['uname', '-m']).stdout.strip() != 'x86_64':
        blockers.append('The Mihomo binary requires amd64')
    if 'microsoft' in read('/proc/sys/kernel/osrelease').lower():
        blockers.append('WSL is not a supported gateway target')
    if read('/proc/1/comm').strip() != 'systemd' or pathlib.Path('/.dockerenv').exists():
        blockers.append('The target must run its own systemd and Linux network namespace')
    if not shutil.which('ip') or not shutil.which('ss'):
        blockers.append('Install iproute2 before preparing the target')
    else:
        link = command(['ip', '-j', '-4', 'address', 'show', 'dev', interface])
        addresses = json.loads(link.stdout) if link.returncode == 0 and link.stdout.strip() else []
        matching = [a for entry in addresses for a in entry.get('addr_info', [])
                    if a.get('local') == str(address.ip) and a.get('prefixlen') == address.network.prefixlen]
        if not matching:
            blockers.append('Configure the expected static LAN address on ' + interface + ' before deployment')
        elif any(a.get('dynamic') or a.get('valid_life_time', 4294967295) not in ('forever', 4294967295)
                 for a in matching):
            blockers.append('The gateway address must be static, outside the upstream DHCP pool')
        routes = json.loads(command(['ip', '-j', '-4', 'route', 'show', 'default']).stdout or '[]')
        if not any(r.get('dev') == interface and r.get('gateway') == str(gateway) for r in routes):
            blockers.append('Configure the expected upstream default route before deployment')
        if any(r.get('dev') and r.get('dev') != interface for r in routes):
            blockers.append('Another interface owns an IPv4 default route; '
                            'set never-default on secondary interfaces to prevent routing loops')
        check_secondary_interface_loops(interface, vpn_interface, address, blockers)
        installed = pathlib.Path('/opt/home-gateway/config/gateway.yaml').exists()
        for line in command(['ss', '-H', '-lntup']).stdout.splitlines():
            fields = line.split()
            if len(fields) < 6:
                continue
            host, _, port = fields[4].rpartition(':')
            host = host.split('%')[0].strip('[]')
            if port == '53' and host in (str(address.ip), '*', '0.0.0.0', '::'):
                if 'systemd-resolve' not in line:
                    blockers.append('Another DNS service owns the gateway DNS port')
            if ((host, port) in ((controller[0], str(controller[1])), ('127.0.0.1', '7893'), ('127.0.0.1', '7897'))
                    or (host in ('*', '0.0.0.0', '::') and port in (str(controller[1]), '7893', '7897'))
                    or (controller[0] == '0.0.0.0' and port == str(controller[1]))):
                if not (installed and 'mihomo' in line):
                    blockers.append('Another process owns a gateway proxy or controller port')
    if re.search(r'^ENABLED\s*=\s*yes\s*$', read('/etc/ufw/ufw.conf'), re.MULTILINE):
        blockers.append('UFW is enabled; use a dedicated target without another firewall manager')
    for service in ('firewalld', 'nftables'):
        if (command(['systemctl', 'is-active', '--quiet', service]).returncode == 0
                or command(['systemctl', 'is-enabled', '--quiet', service]).returncode == 0):
            blockers.append('Another firewall manager is active or enabled: ' + service)
    if shutil.which('nft'):
        result = command(['nft', '-j', 'list', 'tables'])
        if result.returncode:
            blockers.append('Unable to inspect the current firewall')
        else:
            allowed_tables = {('inet', 'home_gateway_base'), ('inet', 'home_gateway_proxy')}
            allowed_tables |= workload_firewall_tables()
            if any((item['table'].get('family'), item['table']['name']) not in allowed_tables
                   and not managed_tailscale_table(item['table'].get('family'), item['table']['name'])
                   for item in json.loads(result.stdout).get('nftables', []) if 'table' in item):
                blockers.append('Unmanaged firewall tables exist; '
                                'remove unrelated firewall configuration before preparing the gateway')
    else:
        changes.append('Install nftables')
    if not shutil.which('openconnect'):
        changes.append('Install openconnect')
    if not pathlib.Path('/usr/share/vpnc-scripts/vpnc-script').exists():
        changes.append('Install vpnc-scripts')
    if not shutil.which('curl') or not pathlib.Path('/etc/ssl/certs/ca-certificates.crt').exists():
        changes.append('Install curl and CA certificates')
    if not shutil.which('modprobe'):
        changes.append('Install kmod')
    if command(['/usr/bin/python3', '-c', 'import yaml']).returncode:
        changes.append('Install python3-yaml')
    if command(['systemctl', 'is-active', '--quiet', 'systemd-resolved']).returncode:
        blockers.append('Enable systemd-resolved before preparing the gateway')
    if not pathlib.Path('/dev/net/tun').exists():
        changes.append('Load the TUN kernel module')
    if not sleep_targets_masked():
        changes.append('Mask system sleep and suspend targets')
    if read(NO_REBOOT_CONF) != NO_REBOOT_BODY:
        changes.append('Disable unattended-upgrades automatic reboot')
    tailscale_installed = bool(shutil.which('tailscale'))
    tailscale_exit = value.get('tailscale_exit', False)
    if not isinstance(tailscale_exit, bool):
        blockers.append('tailscale_exit must be a boolean')
    if tailscale_exit and not tailscale_installed:
        blockers.append('Install Tailscale before enabling tailscale_exit')
    if tailscale_installed:
        existing_ts_sysctl = read(TAILSCALE_SYSCTL)
        if existing_ts_sysctl and existing_ts_sysctl != TAILSCALE_SYSCTL_BODY:
            blockers.append('Existing Tailscale compatibility sysctl file differs; inspect manually')
        elif existing_ts_sysctl != TAILSCALE_SYSCTL_BODY or read(TAILSCALE_DROPIN) != TAILSCALE_SERVICE_BODY:
            changes.append('Configure Tailscale nftables and src_valid_mark compatibility')
    ra = networkd_ra(interface) if tailscale_exit else None
    if ra and (read(ra['path']) != UPLINK_RA or not ra['loaded']):
        changes.append('Enable persistent uplink IPv6 router advertisements')
    if read(SYSCTL) != sysctl_text(interface, tailscale_exit, bool(ra)):
        changes.append('Write gateway forwarding settings for ' + interface)
    if any(read('/proc/sys/' + key).strip() != expected
           for key, expected in sysctls(interface, tailscale_exit, bool(ra)).items()):
        changes.append('Apply gateway forwarding settings')
    return {'supported': not blockers, 'ready': not blockers and not changes,
            'blockers': sorted(set(blockers)), 'changes': changes}


def write_owned(path, body):
    path = pathlib.Path(path)
    BACKUP.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = BACKUP / path.name
    absent = BACKUP / (path.name + '.absent')
    if not saved.exists() and not absent.exists():
        if path.exists():
            shutil.copy2(path, saved)
            saved.chmod(0o600)
        else:
            absent.touch(mode=0o600)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o644)


def apply(value):
    report = inspect(value)
    if report['blockers'] or report['ready']:
        return report
    interface, _, _, _, _ = settings(value)
    dependencies = []
    install_nft = not shutil.which('nft')
    if command(['/usr/bin/python3', '-c', 'import yaml']).returncode:
        dependencies.append('python3-yaml')
    if install_nft:
        dependencies.append('nftables')
    if not shutil.which('openconnect'):
        dependencies.append('openconnect')
    if not pathlib.Path('/usr/share/vpnc-scripts/vpnc-script').exists():
        dependencies.append('vpnc-scripts')
    if not shutil.which('curl') or not pathlib.Path('/etc/ssl/certs/ca-certificates.crt').exists():
        dependencies += ['curl', 'ca-certificates']
    if not shutil.which('modprobe'):
        dependencies.append('kmod')
    if dependencies:
        run(APT + ['update'])
        run(APT + ['install', '-y', '--no-install-recommends'] + dependencies)
        if install_nft:
            run(['systemctl', 'disable', '--now', 'nftables'])
    if not pathlib.Path('/dev/net/tun').exists():
        run(['modprobe', 'tun'])
    if not sleep_targets_masked():
        run(['systemctl', 'mask', *SLEEP_TARGETS])
    if read(NO_REBOOT_CONF) != NO_REBOOT_BODY:
        write_owned(NO_REBOOT_CONF, NO_REBOOT_BODY)
    if shutil.which('tailscale'):
        ts_changed = False
        if read(TAILSCALE_SYSCTL) != TAILSCALE_SYSCTL_BODY:
            write_owned(TAILSCALE_SYSCTL, TAILSCALE_SYSCTL_BODY)
            run(['sysctl', '-p', str(TAILSCALE_SYSCTL)])
            ts_changed = True
        if read(TAILSCALE_DROPIN) != TAILSCALE_SERVICE_BODY:
            write_owned(TAILSCALE_DROPIN, TAILSCALE_SERVICE_BODY)
            ts_changed = True
        if ts_changed:
            run(['systemctl', 'daemon-reload'])
            if command(['systemctl', 'is-active', '--quiet', 'tailscaled']).returncode == 0:
                run(['systemctl', 'restart', 'tailscaled'])
    tailscale_exit = value.get('tailscale_exit', False)
    ra = networkd_ra(interface) if tailscale_exit else None
    desired_sysctl = sysctl_text(interface, tailscale_exit, bool(ra))
    if read(SYSCTL) != desired_sysctl:
        write_owned(SYSCTL, desired_sysctl)
    run(['sysctl', '-p', str(SYSCTL)])
    if ra and (read(ra['path']) != UPLINK_RA or not ra['loaded']):
        if read(ra['path']) != UPLINK_RA:
            write_owned(ra['path'], UPLINK_RA)
        run(['networkctl', 'reload'])
        run(['networkctl', 'reconfigure', interface])
        run(['/lib/systemd/systemd-networkd-wait-online', '--interface=' + interface + ':routable',
             '--ipv4', '--timeout=15'])
    return inspect(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error('Run the host initializer through sudo')
    value = json.load(sys.stdin)
    report = apply(value) if args.apply else inspect(value)
    print(json.dumps(report))
    return 2 if report['blockers'] or (args.apply and not report['ready']) else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps({'supported': False, 'ready': False, 'blockers': [str(error)], 'changes': []}))
        raise SystemExit(2)
