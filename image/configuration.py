import copy
import pathlib
import yaml
from network import DATA, controller_listener, tailscale_exit_enabled
from runtime import CONFIG

SUBSCRIPTION_SECTIONS = ('proxies', 'proxy-groups', 'rules', 'proxy-providers', 'rule-providers')
POLICY_SECTIONS = ('proxies', 'proxy-groups', 'proxy-providers', 'rules', 'rule-providers')
POLICY_FIELDS = {'schema', 'roles', 'rules', 'rule-providers', 'metadata'}
BUILTIN_TARGETS = {'DIRECT', 'REJECT', 'REJECT-DROP', 'PASS', 'COMPATIBLE'}


def _policy_enabled(config):
    policy = config.get('policy')
    if policy is None:
        return False
    if not isinstance(policy, dict):
        raise ValueError('Gateway policy settings must be a mapping')
    enabled = policy.get('enabled', False)
    if not isinstance(enabled, bool):
        raise ValueError('Gateway policy enabled must be a boolean')
    return enabled


def policy_path(config):
    policy = config.get('policy') or {}
    filename = policy.get('file')
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError('Gateway policy file is required when policy is enabled')
    path = pathlib.Path(filename)
    return path if path.is_absolute() else CONFIG.parent / path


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


def validate_policy(value, base=None):
    if not isinstance(value, dict):
        raise ValueError('Gateway policy must be a mapping')
    if value.get('schema') != 1:
        raise ValueError('Unsupported gateway policy schema')
    extra = sorted(set(value) - POLICY_FIELDS)
    if extra:
        raise ValueError('Unsupported gateway policy field: ' + extra[0])
    roles = value.get('roles')
    if not isinstance(roles, list) or not roles or any(
            not isinstance(role, str) or not role.strip() for role in roles):
        raise ValueError('Gateway policy roles must be a non-empty list of names')
    if len(set(roles)) != len(roles):
        raise ValueError('Gateway policy roles must be unique')
    rules = value.get('rules')
    if not isinstance(rules, list) or not rules or any(
            not isinstance(rule, str) or not rule.strip() for rule in rules):
        raise ValueError('Gateway policy rules must be a non-empty list of strings')
    if not rules[-1].upper().startswith('MATCH,'):
        raise ValueError('Gateway policy rules must end with MATCH')
    if any(rule.upper().startswith('MATCH,') for rule in rules[:-1]):
        raise ValueError('Only the final gateway policy rule may be MATCH')
    providers = value.get('rule-providers', {})
    if not isinstance(providers, dict):
        raise ValueError('Gateway policy rule-providers must be a mapping')
    allowed_targets = set(roles) | BUILTIN_TARGETS
    for rule in rules:
        rule_set, target = _rule_reference(rule)
        if rule_set and rule_set not in providers:
            raise ValueError('Gateway policy references an unknown rule provider: ' + rule_set)
        if target and target not in allowed_targets:
            raise ValueError('Gateway policy rule targets an undeclared role: ' + target)
    result = {'schema': 1, 'roles': list(roles), 'rules': list(rules),
              'rule-providers': copy.deepcopy(providers)}
    for name, provider in result['rule-providers'].items():
        if not isinstance(name, str) or not name or not isinstance(provider, dict):
            raise ValueError('Invalid gateway policy rule provider')
        path = provider.get('path')
        if provider.get('type') == 'file' and isinstance(path, str) and path:
            if not pathlib.Path(path).is_absolute():
                if base is None:
                    raise ValueError('Relative gateway policy rule-provider path requires a policy file')
                provider['path'] = str((pathlib.Path(base) / path).resolve())
    if 'metadata' in value:
        if not isinstance(value['metadata'], dict):
            raise ValueError('Gateway policy metadata must be a mapping')
        result['metadata'] = copy.deepcopy(value['metadata'])
    return result


def load_policy(config):
    path = policy_path(config)
    try:
        body = yaml.safe_load(path.read_text())
    except OSError:
        raise ValueError('Gateway policy file is missing') from None
    except yaml.YAMLError:
        raise ValueError('Gateway policy file is not valid YAML') from None
    return validate_policy(body, path.parent)


def render_mihomo(config, subscription=None, policy=None):
    tailscale_exit_enabled(config)
    policy_enabled = _policy_enabled(config)
    if policy is not None and not policy_enabled:
        raise ValueError('Gateway policy input provided but policy is disabled')
    if policy_enabled:
        policy = load_policy(config) if policy is None else validate_policy(policy)
    mihomo = {}
    if config.get('subscription', {}).get('enabled', False):
        if subscription is None:
            subscription = yaml.safe_load((DATA / 'subscription/current.yaml').read_text())
        if not isinstance(subscription, dict):
            raise ValueError('The subscription is not a Clash configuration')
        for section in ('proxy-groups', 'rules'):
            if policy_enabled and section == 'rules':
                continue
            if not isinstance(subscription.get(section), list) or not subscription[section]:
                raise ValueError('The subscription is missing groups or rules')
        if not subscription.get('proxies') and not subscription.get('proxy-providers'):
            raise ValueError('The subscription has no nodes')
        names = {group['name'] for group in subscription['proxy-groups']}
        if not set(config['subscription'].get('required_groups', [])).issubset(names):
            raise ValueError('The subscription renamed a required proxy group')
        sections = ('proxies', 'proxy-groups', 'proxy-providers') if policy_enabled else SUBSCRIPTION_SECTIONS
        mihomo = {key: copy.deepcopy(subscription[key]) for key in sections if key in subscription}
    runtime_mihomo = copy.deepcopy(config['mihomo'])
    if policy_enabled:
        overlap = sorted(set(runtime_mihomo) & set(POLICY_SECTIONS))
        if overlap:
            raise ValueError('runtime.mihomo must not contain policy-owned fields: ' + overlap[0])
    mihomo.update(runtime_mihomo)
    if policy_enabled:
        policy_settings = config.get('policy') or {}
        mapping = policy_settings.get('roles')
        if not isinstance(mapping, dict):
            raise ValueError('Gateway policy roles must map to gateway nodes')
        missing = [role for role in policy['roles'] if role not in mapping]
        if missing:
            raise ValueError('Gateway policy roles are not mapped: ' + ', '.join(missing))
        extra = sorted(set(mapping) - set(policy['roles']))
        if extra:
            raise ValueError('Gateway policy maps unknown roles: ' + ', '.join(extra))
        known_groups = {group.get('name') for group in mihomo.get('proxy-groups', [])
                        if isinstance(group, dict)}
        known_proxies = {proxy.get('name') for proxy in mihomo.get('proxies', [])
                         if isinstance(proxy, dict)}
        role_groups = []
        for role in policy['roles']:
            target = mapping[role]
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
    mihomo['interface-name'] = config['network']['interface']
    mihomo.setdefault('profile', {})['store-selected'] = True
    mihomo['sniffer'] = {'enable': True, 'parse-pure-ip': True, 'override-destination': True,
                         'sniff': {'HTTP': {'ports': [80, '8080-8880'], 'override-destination': True},
                                   'TLS': {'ports': [443, 8443], 'override-destination': True},
                                   'QUIC': {'ports': [443, 8443], 'override-destination': True}}}
    for key in ('external-controller-pipe', 'external-controller-unix', 'external-controller-tls',
                'redir-port', 'port', 'socks-port', 'listeners'):
        mihomo.pop(key, None)
    return mihomo
