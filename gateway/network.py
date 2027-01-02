"""Firewall tables, transparent proxy policy routing, DNS listener, and Tailscale routes."""
import ipaddress
import json
import pathlib
import re
import shutil
import struct
import subprocess

try:
    from . import config as _config
except ImportError:
    import config as _config

controller_listener = _config.controller_listener
read_json = _config.read_json
save_json = _config.save_json
tailscale_exit_enabled = _config.tailscale_exit_enabled

# Leave Tailscale's reserved bits 16:23 (0xff0000) clear, including its connmark rules.
MARK = '0x7001'
DNS_BYPASS_MARK = 0x7053
DNS_BYPASS_MARK_HEX = '0x7053'
DNS_FILTER_PORT = 1053
TABLE = '17001'
RULE_PRIORITY = '17001'
TAILSCALE_INTERFACE = 'tailscale0'
TAILSCALE_CLIENTS = '100.64.0.0/10'
TAILSCALE_UDP_PORT = 41641
TAILSCALE_DEFAULTS = pathlib.Path('/etc/default/tailscaled')
RESOLVED_DROPIN = pathlib.Path('/etc/systemd/resolved.conf.d/90-home-gateway.conf')


def tailscale_udp_port(defaults_file=TAILSCALE_DEFAULTS):
    """Return tailscaled's configured WireGuard UDP port, defaulting to 41641."""
    path = pathlib.Path(defaults_file)
    if path.is_file():
        for raw in path.read_text(errors='ignore').splitlines():
            line = raw.strip()
            if line.startswith('PORT='):
                value = line.split('=', 1)[1].strip().strip('"').strip("'")
                if value.isdigit() and 1 <= int(value) <= 65535:
                    return int(value)
    return TAILSCALE_UDP_PORT


def configure_udp_gro(config):
    """Enable Linux UDP GRO forwarding on the uplink NIC when Tailscale exit node is enabled."""
    if not tailscale_exit_enabled(config) or not shutil.which('ethtool'):
        return False
    lan = interface_name(config['network']['interface'])
    return run(['ethtool', '-K', lan, 'rx-udp-gro-forwarding', 'on', 'rx-gro-list', 'off'],
               check=False).returncode == 0


def synthesize_ipv4_only_nodata(packet):
    """Return an RFC 4074 NOERROR/NODATA reply for IN AAAA(28) and HTTPS(65) queries, else None."""
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < 17:
        return None
    txid, flags, qdcount, ancount, nscount, _ = struct.unpack('!6H', packet[:12])
    if (flags & 0x8000) != 0 or (flags & 0x7800) != 0 or qdcount != 1 or ancount != 0 or nscount != 0:
        return None
    offset = 12
    for _ in range(128):
        if offset >= len(packet):
            return None
        length = packet[offset]
        if length == 0:
            offset += 1
            break
        if (length & 0xC0) != 0:
            return None
        offset += 1 + length
        if offset > len(packet) or offset - 12 > 255:
            return None
    else:
        return None
    if offset + 4 > len(packet):
        return None
    qtype, qclass = struct.unpack('!2H', packet[offset:offset + 4])
    if qclass != 1 or qtype not in (28, 65):
        return None
    resp_flags = 0x8080 | (flags & 0x0110)
    return struct.pack('!6H', txid, resp_flags, 1, 0, 0, 0) + bytes(packet[12:offset + 4])


def lan_service_ports(config):
    ports = config['network'].get('lan_service_ports', [])
    if not isinstance(ports, list):
        raise ValueError('network.lan_service_ports must be a list of TCP ports')
    validated = set()
    for port in ports:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError('Invalid TCP port in network.lan_service_ports')
        validated.add(port)
    return sorted(validated)


def run(args, check=True, input=None, env=None):
    return subprocess.run(args, input=input, text=True, capture_output=True,
                          timeout=25, check=check, env=env)


def read_policy():
    value = read_json(_config.DATA / 'vpn-policy.json')
    if isinstance(value, dict):
        return value
    return {'up': False, 'prefixes': [], 'dns': [], 'domains': []}


def validated_networks(values):
    return sorted({str(ipaddress.IPv4Network(v, strict=False)) for v in values})


def interface_name(value):
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', value):
        raise ValueError('Invalid network interface name')
    return value


def corporate_dns(prefixes, dns):
    """Keep only corporate VPN DNS servers (covered by split routes or non-global IPv4)."""
    networks = []
    for value in prefixes:
        network = ipaddress.IPv4Network(value, strict=False)
        if network.prefixlen != 0:
            networks.append(network)
    kept = []
    for raw in dns:
        address = ipaddress.IPv4Address(raw)
        if address.is_loopback or address.is_multicast or address.is_unspecified:
            continue
        if not address.is_global or any(address in network for network in networks):
            text = str(address)
            if text not in kept:
                kept.append(text)
    return kept


def advertised_prefixes(policy):
    prefixes = list(policy.get('prefixes', []))
    dns = corporate_dns(prefixes, policy.get('dns', []))
    values = prefixes + [value + '/32' for value in dns]
    networks = [ipaddress.IPv4Network(value, strict=False) for value in values]
    reserved = ipaddress.IPv4Network(TAILSCALE_CLIENTS)
    if any(network.prefixlen == 0 or network.overlaps(reserved) for network in networks):
        raise ValueError('VPN routes overlap the Tailnet or contain a default route')
    return [str(network) for network in ipaddress.collapse_addresses(networks)]


def desired_routes(policy, preferences):
    published = preferences.get('AdvertiseRoutes') or []
    return advertised_prefixes(policy) if '0.0.0.0/0' in published else []


def replace_table(name, definition):
    exists = run(['nft', 'list', 'table', 'inet', name], check=False).returncode == 0
    commands = (f'delete table inet {name}\n' if exists else '') + definition
    try:
        run(['nft', '-f', '-'], input=commands)
    except subprocess.CalledProcessError as error:
        raise RuntimeError('nft rules rejected: ' + error.stderr.strip()) from error


def apply_base(config, policy):
    lan = interface_name(config['network']['interface'])
    vpn = interface_name(config['vpn']['interface'])
    clients = ', '.join(validated_networks(config['network']['clients']))
    prefixes = list(policy.get('prefixes', []))
    dns = corporate_dns(prefixes, policy.get('dns', []))
    corporate = ', '.join(validated_networks(prefixes + [x + '/32' for x in dns]))
    corporate_elements = f'elements = {{ {corporate} }};' if corporate else ''
    controller_address, controller_port = controller_listener(config)
    guarded_ports = sorted(set(lan_service_ports(config)) | (
        set() if ipaddress.IPv4Address(controller_address).is_loopback else {controller_port}
    ))
    port_rules = ''
    if guarded_ports:
        ports_expr = ', '.join(str(port) for port in guarded_ports)
        port_rules = f'''    iifname "lo" tcp dport {{ {ports_expr} }} accept
    iifname != "{vpn}" ip saddr @clients tcp dport {{ {ports_expr} }} accept
    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} tcp dport {{ {ports_expr} }} accept
    tcp dport {{ {ports_expr} }} counter reject with tcp reset
'''
    dns_guard = f'''    iifname "lo" meta l4proto {{ tcp, udp }} th dport {DNS_FILTER_PORT} accept
    iifname != "{vpn}" ip saddr @clients meta l4proto {{ tcp, udp }} th dport {DNS_FILTER_PORT} accept
    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} meta l4proto {{ tcp, udp }} th dport {DNS_FILTER_PORT} accept
    meta l4proto {{ tcp, udp }} th dport {DNS_FILTER_PORT} counter reject
'''
    remote_guard = remote_nat = ipv6_guard = remote_mss = ts_ipv6_in = ts_ipv6_out = ''
    if tailscale_exit_enabled(config):
        ts_port = tailscale_udp_port()
        ts_ipv6_in = f'    meta nfproto ipv6 udp dport {ts_port} counter drop\n'
        ts_ipv6_out = (f'    meta nfproto ipv6 udp sport {ts_port} '
                       f'counter reject with icmpv6 type admin-prohibited\n')
        remote_mss = (
            f'    oifname "{TAILSCALE_INTERFACE}" tcp flags syn / syn,rst tcp option maxseg size set rt mtu\n'
            f'    iifname "{TAILSCALE_INTERFACE}" tcp flags syn / syn,rst tcp option maxseg size set rt mtu\n'
        )
        remote_guard = (f'    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} '
                        f'ip daddr @corporate oifname != "{vpn}" counter reject with icmp type admin-prohibited\n')
        remote_nat = (f'    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} '
                      f'oifname {{ "{lan}", "{vpn}" }} counter masquerade\n')
        ipv6_guard = (f'    iifname "{TAILSCALE_INTERFACE}" meta nfproto ipv6 '
                      f'meta l4proto tcp counter reject with tcp reset\n'
                      f'    iifname "{TAILSCALE_INTERFACE}" meta nfproto ipv6 '
                      f'counter reject with icmpv6 type admin-prohibited\n')
    replace_table('home_gateway_base', f'''table inet home_gateway_base {{
  set clients {{ type ipv4_addr; flags interval; auto-merge; elements = {{ {clients} }}; }}
  set corporate {{ type ipv4_addr; flags interval; auto-merge; {corporate_elements} }}
  chain input_guard {{
    type filter hook input priority -5; policy accept;
    iifname "{vpn}" ct state {{ established, related }} accept
    iifname "{vpn}" ip protocol icmp icmp type {{ destination-unreachable, time-exceeded, parameter-problem }} accept
    iifname "{vpn}" counter reject
{ts_ipv6_in}{dns_guard}{port_rules}  }}
  chain forward_guard {{
    type filter hook forward priority -5; policy accept;
    oifname "{vpn}" tcp flags syn / syn,rst tcp option maxseg size set rt mtu
    iifname "{vpn}" tcp flags syn / syn,rst tcp option maxseg size set rt mtu
{remote_mss}    ip saddr @clients ip daddr @corporate oifname != "{vpn}" counter reject with icmp type admin-prohibited
{remote_guard}{ipv6_guard}\
  }}
  chain output_guard {{
    type filter hook output priority -5; policy accept;
{ts_ipv6_out}    ip daddr @corporate oifname != {{ "{vpn}", "lo" }} counter reject with icmp type admin-prohibited
  }}
  chain source_nat {{
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr @clients oifname {{ "{lan}", "{vpn}" }} counter masquerade
{remote_nat}\
  }}
}}\n''')


def resolve_lan_address(config):
    configured = config['network'].get('address')
    if configured:
        return str(ipaddress.IPv4Interface(configured).ip)
    interface = interface_name(config['network']['interface'])
    addresses = json.loads(run(['ip', '-j', '-4', 'address', 'show', 'dev', interface]).stdout)
    try:
        return next(a['local'] for entry in addresses for a in entry.get('addr_info', [])
                    if a.get('scope') == 'global')
    except StopIteration:
        raise RuntimeError(f'No IPv4 address configured on {interface}') from None


def configure_resolved(config, dropin=RESOLVED_DROPIN):
    address = resolve_lan_address(config)
    desired = f'[Resolve]\nDNSStubListenerExtra={address}\nLLMNR=no\nMulticastDNS=no\n'
    dropin = pathlib.Path(dropin)
    dropin.parent.mkdir(parents=True, exist_ok=True)
    changed = not dropin.exists() or dropin.read_text() != desired
    if changed:
        dropin.write_text(desired)
        dropin.chmod(0o644)
    active = run(['systemctl', 'is-active', '--quiet', 'systemd-resolved'], check=False).returncode == 0
    if changed or not active:
        run(['systemctl', 'restart', 'systemd-resolved'])


def proxy_off():
    run(['nft', 'delete', 'table', 'inet', 'home_gateway_proxy'], check=False)
    for mark in (MARK, '0x17001'):
        run(['ip', '-4', 'rule', 'del', 'priority', RULE_PRIORITY, 'fwmark', mark,
             'lookup', TABLE], check=False)
    run(['ip', '-4', 'route', 'flush', 'table', TABLE], check=False)


def proxy_routing_status():
    """Check kernel routing, independently of the proxy's listening socket."""
    rules = json.loads(run(['ip', '-j', '-4', 'rule', 'show']).stdout)
    reserved = [rule for rule in rules if rule.get('priority') == int(RULE_PRIORITY)]

    def number(value):
        return int(str(value), 0) if str(value).startswith('0x') else int(value)

    def matches(rule):
        try:
            return (rule.get('src', 'all') == 'all' and rule.get('dst', 'all') == 'all'
                    and number(rule.get('fwmark', 0)) == number(MARK)
                    and number(rule.get('fwmask', '0xffffffff')) == 0xffffffff
                    and str(rule.get('table')) == TABLE
                    and not any(key in rule for key in ('iif', 'oif', 'uidrange', 'ipproto',
                                                        'sport', 'dport', 'not', 'goto',
                                                        'suppress_prefixlength', 'suppress_ifgroup')))
        except (ValueError, TypeError):
            return False

    rule_present = any(matches(rule) for rule in reserved)
    conflict = any(not matches(rule) for rule in reserved)
    routes = json.loads(run(['ip', '-j', '-4', 'route', 'show', 'table', 'all']).stdout)
    local_route = any(route.get('type') == 'local' and route.get('dev') == 'lo'
                      and str(route.get('table')) == TABLE
                      and route.get('dst') in ('default', '0.0.0.0/0') for route in routes)
    return {'ready': rule_present and local_route and not conflict,
            'rule_present': rule_present, 'local_route_present': local_route,
            'priority_conflict': conflict}


def ensure_proxy_routing():
    """Restore deleted gateway routes without reloading nftables or reconnecting VPN."""
    status = proxy_routing_status()
    if status['priority_conflict']:
        raise RuntimeError('Routing rule priority 17001 is occupied by another rule')
    if not status['local_route_present']:
        run(['ip', '-4', 'route', 'replace', 'local', '0.0.0.0/0', 'dev', 'lo', 'table', TABLE])
    if not status['rule_present']:
        run(['ip', '-4', 'rule', 'add', 'priority', RULE_PRIORITY, 'fwmark', MARK, 'lookup', TABLE])
    return not status['ready']


def proxy_on(config, policy):
    lan = interface_name(config['network']['interface'])
    lan_address = resolve_lan_address(config)
    clients = ', '.join(validated_networks(config['network']['clients']))
    prefixes = list(policy.get('prefixes', []))
    dns = corporate_dns(prefixes, policy.get('dns', []))
    corporate = ', '.join(validated_networks(prefixes + [x + '/32' for x in dns]))
    corporate_elements = f'elements = {{ {corporate} }};' if corporate else ''
    exit_enabled = tailscale_exit_enabled(config)
    remote_divert = (f'    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} counter jump proxy\n'
                     if exit_enabled else '')
    remote_dns = (
        f'    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} fib daddr type local '
        f'udp dport 53 counter dnat ip to {lan_address}:{DNS_FILTER_PORT}\n'
        f'    iifname "{TAILSCALE_INTERFACE}" ip saddr {TAILSCALE_CLIENTS} fib daddr type local '
        f'tcp dport 53 counter dnat ip to {lan_address}:{DNS_FILTER_PORT}\n'
        if exit_enabled else ''
    )
    ensure_proxy_routing()
    replace_table('home_gateway_proxy', f'''table inet home_gateway_proxy {{
  set clients {{ type ipv4_addr; flags interval; auto-merge; elements = {{ {clients} }}; }}
  set corporate {{ type ipv4_addr; flags interval; auto-merge; {corporate_elements} }}
  chain dns_prerouting {{
    type nat hook prerouting priority dstnat; policy accept;
    iifname "{lan}" ip saddr @clients ip daddr {lan_address} udp dport 53 counter dnat ip to {lan_address}:{DNS_FILTER_PORT}
    iifname "{lan}" ip saddr @clients ip daddr {lan_address} tcp dport 53 counter dnat ip to {lan_address}:{DNS_FILTER_PORT}
{remote_dns}\
  }}
  chain dns_output {{
    type nat hook output priority -100; policy accept;
    ip daddr 127.0.0.53 meta mark != {DNS_BYPASS_MARK_HEX} udp dport 53 counter dnat ip to 127.0.0.1:{DNS_FILTER_PORT}
    ip daddr 127.0.0.53 meta mark != {DNS_BYPASS_MARK_HEX} tcp dport 53 counter dnat ip to 127.0.0.1:{DNS_FILTER_PORT}
  }}
  chain divert {{
    type filter hook prerouting priority -140; policy accept;
    iifname "{lan}" ip saddr @clients jump proxy
{remote_divert}\
  }}
  chain proxy {{
    fib daddr type local return
    ip daddr @corporate return
    ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 }} return
    meta l4proto {{ tcp, udp }} th dport {{ 53, {DNS_FILTER_PORT} }} return
    meta l4proto {{ tcp, udp }} counter tproxy ip to 127.0.0.1:7893 meta mark set {MARK} accept
  }}
}}\n''')
