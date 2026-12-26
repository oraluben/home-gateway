"""Appliance paths, policy validation, Mihomo rendering, and OpenConnect auth inputs."""
import base64
import binascii
import copy
import ipaddress
import json
import os
import pathlib
import re
import uuid
import yaml

PROJECT = pathlib.Path(os.environ.get('HOME_GATEWAY_ROOT', '/opt/home-gateway'))
DATA = pathlib.Path(os.environ.get('HOME_GATEWAY_DATA', str(PROJECT / 'data')))
RUN = pathlib.Path(os.environ.get('HOME_GATEWAY_RUN', '/run/home-gateway'))
CONFIG = pathlib.Path(os.environ.get('HOME_GATEWAY_CONFIG', str(PROJECT / 'config/gateway.yaml')))

NODE_SECTIONS = ('proxies', 'proxy-groups', 'proxy-providers')
POLICY_SECTIONS = ('proxies', 'proxy-groups', 'proxy-providers', 'rules', 'rule-providers')
POLICY_FIELDS = {'rules', 'rule-providers'}
BUILTIN_TARGETS = {'DIRECT', 'REJECT', 'REJECT-DROP', 'PASS', 'COMPATIBLE'}


def load_config(path=None):
    target = pathlib.Path(path) if path is not None else CONFIG
    value = yaml.safe_load(target.read_text())
    if not isinstance(value, dict):
        raise ValueError('Gateway configuration must be a mapping')
    return value


def save_json(path, value, mode=0o600):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:8]}.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path, default=None):
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def tailscale_exit_enabled(config):
    value = config['network'].get('tailscale_exit', False)
    if not isinstance(value, bool):
        raise ValueError('network.tailscale_exit must be a boolean')
    return value


def controller_listener(config):
    host, separator, port = config['mihomo'].get('external-controller', '127.0.0.1:9090').rpartition(':')
    address = ipaddress.IPv4Address(host)
    port = int(port)
    if not separator or not 1 <= port <= 65535 or address.is_multicast:
        raise ValueError('The controller must bind to a valid IPv4 address and port')
    secret = config['mihomo'].get('secret')
    if not address.is_loopback and (not isinstance(secret, str) or not secret.strip()):
        raise ValueError('A non-loopback controller requires an access key')
    return str(address), port


def controller_connect_host(address):
    return '127.0.0.1' if address == '0.0.0.0' else address


def policy_dir():
    return CONFIG.parent / 'policy'


def mihomo_env(policy_root=None, base=None):
    env = dict(os.environ if base is None else base)
    target = pathlib.Path(policy_root) if policy_root is not None else policy_dir()
    env['SAFE_PATHS'] = str(target.resolve())
    return env


def policy_file():
    return policy_dir() / 'policy.yaml'


def _role_mapping(config):
    policy = config.get('policy')
    if not isinstance(policy, dict):
        raise ValueError('Gateway policy settings must be a mapping')
    roles = policy.get('roles')
    if not isinstance(roles, dict) or not roles:
        raise ValueError('Gateway policy roles must map to gateway nodes')
    return roles


def _rule_reference(rule):
    """Return (rule-set name, target) for simple classical rules."""
    fields = [field.strip() for field in rule.split(',')]
    kind = fields[0].upper()
    if kind in ('AND', 'OR', 'NOT', 'SUB-RULE'):
        return None, None
    if kind == 'MATCH':
        return None, fields[1] if len(fields) > 1 else None
    if len(fields) < 3:
        return None, None
    return (fields[1] if kind == 'RULE-SET' else None), fields[2]


def validate_policy(value, roles, base=None):
    if not isinstance(value, dict):
        raise ValueError('Gateway policy must be a mapping')
    extra = sorted(set(value) - POLICY_FIELDS)
    if extra:
        raise ValueError('Unsupported gateway policy field: ' + extra[0])
    if not isinstance(roles, dict) or not roles:
        raise ValueError('Gateway policy roles must map to gateway nodes')
    rules = value.get('rules')
    if not isinstance(rules, list) or not rules or any(
            not isinstance(rule, str) or not rule.strip() for rule in rules):
        raise ValueError('Gateway policy rules must be a non-empty list of strings')
    if not rules[-1].upper().startswith('MATCH,'):
        raise ValueError('Gateway policy rules must end with MATCH')
    if any(rule.upper().startswith('MATCH,') for rule in rules[:-1]):
        raise ValueError('Only the final gateway policy rule may be MATCH')
    providers = copy.deepcopy(value.get('rule-providers', {}))
    if not isinstance(providers, dict):
        raise ValueError('Gateway policy rule-providers must be a mapping')
    for name, provider in providers.items():
        if not isinstance(name, str) or not name or not isinstance(provider, dict):
            raise ValueError('Invalid gateway policy rule provider')
        kind = provider.get('type')
        if kind == 'inline':
            payload = provider.get('payload')
            if not isinstance(payload, list) or any(not isinstance(entry, str) for entry in payload):
                raise ValueError('Inline gateway policy rule provider payload must be a list of strings')
        elif kind == 'file':
            path = provider.get('path')
            if not isinstance(path, str) or not path:
                raise ValueError('File gateway policy rule provider needs a path')
            if base is None:
                if not pathlib.Path(path).is_absolute():
                    raise ValueError('Relative gateway policy rule-provider path requires a policy directory')
            else:
                root = pathlib.Path(base).resolve()
                target = pathlib.Path(path)
                resolved = (target if target.is_absolute() else root / target).resolve()
                if not resolved.is_relative_to(root):
                    raise ValueError('Gateway policy rule-provider path escapes the policy directory')
                if not resolved.is_file():
                    raise ValueError('Gateway policy rule-provider file is missing: ' + name)
                provider['path'] = str(resolved)
        else:
            raise ValueError('Gateway policy rule providers must be inline or file')
    allowed_targets = set(roles) | BUILTIN_TARGETS
    for rule in rules:
        rule_set, target = _rule_reference(rule)
        if rule_set and rule_set not in providers:
            raise ValueError('Gateway policy references an unknown rule provider: ' + rule_set)
        if target and target not in allowed_targets:
            raise ValueError('Gateway policy rule targets an undeclared role: ' + target)
    return {'rules': list(rules), 'rule-providers': providers}


def load_policy(config):
    path = policy_file()
    try:
        body = yaml.safe_load(path.read_text())
    except OSError:
        raise ValueError('Gateway policy file is missing') from None
    except yaml.YAMLError:
        raise ValueError('Gateway policy file is not valid YAML') from None
    return validate_policy(body, _role_mapping(config), path.parent)


def render_mihomo(config, subscription=None, policy=None):
    tailscale_exit_enabled(config)
    roles = _role_mapping(config)
    policy = load_policy(config) if policy is None else validate_policy(policy, roles)
    mihomo = {}
    if config.get('subscription', {}).get('enabled', False):
        if subscription is None:
            subscription = yaml.safe_load((DATA / 'subscription/current.yaml').read_text())
        if not isinstance(subscription, dict):
            raise ValueError('The subscription is not a Clash configuration')
        groups = subscription.get('proxy-groups')
        if not isinstance(groups, list) or not groups:
            raise ValueError('The subscription is missing groups')
        if not subscription.get('proxies') and not subscription.get('proxy-providers'):
            raise ValueError('The subscription has no nodes')
        names = {group['name'] for group in groups if isinstance(group, dict) and 'name' in group}
        if not set(config['subscription'].get('required_groups', [])).issubset(names):
            raise ValueError('The subscription renamed a required proxy group')
        mihomo = {key: copy.deepcopy(subscription[key]) for key in NODE_SECTIONS if key in subscription}
    runtime_mihomo = copy.deepcopy(config['mihomo'])
    overlap = sorted(set(runtime_mihomo) & set(POLICY_SECTIONS))
    if overlap:
        raise ValueError('runtime.mihomo must not contain policy-owned fields: ' + overlap[0])
    mihomo.update(runtime_mihomo)
    known_groups = {group.get('name') for group in mihomo.get('proxy-groups', [])
                    if isinstance(group, dict)}
    known_proxies = {proxy.get('name') for proxy in mihomo.get('proxies', [])
                     if isinstance(proxy, dict)}
    role_groups = []
    for role, target in roles.items():
        if not isinstance(role, str) or not role.strip():
            raise ValueError('Gateway policy role names must be non-empty')
        if not isinstance(target, str) or not target or target == role:
            raise ValueError('Gateway policy role has an invalid target: ' + role)
        if target not in BUILTIN_TARGETS and target not in known_groups and target not in known_proxies:
            raise ValueError('Gateway policy role targets an unknown subscription entry: ' + target)
        if role in known_groups or role in known_proxies:
            raise ValueError('Gateway policy role conflicts with a subscription entry: ' + role)
        role_groups.append({'name': role, 'type': 'select', 'proxies': [target]})
    mihomo['proxy-groups'] = list(mihomo.get('proxy-groups', [])) + role_groups
    mihomo['rules'] = copy.deepcopy(policy['rules'])
    if policy.get('rule-providers'):
        mihomo['rule-providers'] = copy.deepcopy(policy['rule-providers'])
    else:
        mihomo.pop('rule-providers', None)
    mihomo['tun'] = {'enable': False}
    mihomo['dns'] = {'enable': False}
    mihomo['ipv6'] = False
    mihomo['allow-lan'] = False
    mihomo['bind-address'] = '127.0.0.1'
    mihomo['mixed-port'] = 7897
    mihomo['tproxy-port'] = 7893
    address, port = controller_listener(config)
    mihomo['external-controller'] = f'{address}:{port}'
    mihomo['log-level'] = 'info'
    # Do not pin global interface-name: local processes using 127.0.0.1:7897 must
    # allow internal-egress -> DIRECT sockets to follow kernel routes into vpn0.
    mihomo.pop('interface-name', None)
    mihomo.setdefault('profile', {})['store-selected'] = True
    mihomo['sniffer'] = {'enable': True, 'parse-pure-ip': True, 'override-destination': True,
                         'sniff': {'HTTP': {'ports': [80, '8080-8880'], 'override-destination': True},
                                   'TLS': {'ports': [443, 8443], 'override-destination': True},
                                   'QUIC': {'ports': [443, 8443], 'override-destination': True}}}
    for key in ('external-controller-pipe', 'external-controller-unix', 'external-controller-tls',
                'redir-port', 'port', 'socks-port', 'listeners'):
        mihomo.pop(key, None)
    return mihomo


def validate_totp(value, encoding=None):
    value = value.strip()
    if encoding not in (None, 'base32'):
        raise ValueError('Unsupported TOTP seed encoding')
    if encoding == 'base32' and not value.startswith('base32:'):
        value = 'base32:' + value
    try:
        if value.startswith('base32:'):
            seed = value[7:].rstrip('=').upper()
            if not re.fullmatch('[A-Z2-7]+', seed):
                raise ValueError()
            base64.b32decode(seed + '=' * (-len(seed) % 8))
            return 'base32:' + seed
        if not re.fullmatch('[0-9a-fA-F]+', value):
            raise ValueError()
        bytes.fromhex(value)
        return value.upper()
    except (ValueError, binascii.Error):
        raise ValueError('Invalid TOTP seed; use base32: followed by a Base32 seed, or hexadecimal data') from None


def openconnect_command(vpn, config_directory):
    def file_path(name):
        path = pathlib.Path(vpn[name])
        path = path if path.is_absolute() else pathlib.Path(config_directory) / path
        if not path.is_file():
            raise ValueError('VPN credential file is missing')
        return path

    command = ['openconnect', '--non-inter',
               '--reconnect-timeout=' + str(vpn.get('reconnect_timeout', 30)),
               '--interface=' + vpn['interface'], '--user=' + vpn['username'],
               '--script=' + str(pathlib.Path(__file__).with_name('vpn_hook.py'))]
    password = file_path('password_file') if vpn.get('password_file') else None
    if password:
        command.append('--passwd-on-stdin')
    if vpn.get('token_mode') or vpn.get('token_file'):
        if vpn.get('token_mode') != 'totp' or not vpn.get('token_file'):
            raise ValueError('Only TOTP token files are supported')
        token = file_path('token_file')
        validate_totp(token.read_text())
        command += ['--token-mode=totp', '--token-secret=@' + str(token)]
    elif not password:
        raise ValueError('VPN requires a password or a TOTP token')
    command.append(vpn['server'])
    return command, password
