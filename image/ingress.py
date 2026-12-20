"""Validated appliance listeners shared by rendering, firewall and diagnostics."""
import ipaddress
from topology import Topology, boolean, component_enabled


def controller_listener(config):
    host, separator, port = config.get('mihomo', {}).get('external-controller', '127.0.0.1:9090').rpartition(':')
    address = ipaddress.IPv4Address(host)
    port = int(port)
    if not separator or not 1 <= port <= 65535 or address.is_unspecified or address.is_multicast:
        raise ValueError('The controller must bind to a specific IPv4 address and valid port')
    secret = config.get('mihomo', {}).get('secret')
    if not address.is_loopback and (not isinstance(secret, str) or not secret.strip()):
        raise ValueError('A LAN controller requires an access key')
    return str(address), port


def direct_socks_listener(config):
    options = config.get('clash', {}).get('direct_socks', {})
    if not isinstance(options, dict):
        raise ValueError('clash.direct_socks must be a mapping')
    enabled = boolean(options.get('enabled', False), 'clash.direct_socks.enabled')
    if not enabled or not component_enabled(config, 'clash'):
        return None
    port = options.get('port', 17890)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('Direct SOCKS port must be an integer between 1024 and 65535')
    if port in (7893, 7897, controller_listener(config)[1]):
        raise ValueError('Direct SOCKS port conflicts with another appliance listener')
    address = Topology.parse(config['network']).lan.address
    if not address:
        raise ValueError('Direct SOCKS requires a static LAN address')
    address = ipaddress.IPv4Interface(address).ip
    if address.is_unspecified or address.is_multicast or address.is_loopback:
        raise ValueError('Direct SOCKS requires a specific LAN IPv4 address')
    return {'name': 'direct-socks', 'type': 'socks', 'listen': str(address), 'port': port,
            'udp': True, 'proxy': 'DIRECT'}
