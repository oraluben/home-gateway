import io
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import deploy
from gateway import prepare as host

INPUT = {'interface': 'lan0', 'vpn_interface': 'vpn0',
         'network': {'address': '192.168.1.201/24', 'gateway': '192.168.1.1', 'dns': ['192.168.1.1']},
         'controller': '0.0.0.0:9090'}


class HostTests(unittest.TestCase):
    def test_exit_forwarding_preserves_router_advertisements_and_low_source_marks(self):
        values = host.sysctls('lan0', True)
        self.assertEqual(values['net/ipv6/conf/all/forwarding'], '1')
        self.assertEqual(values['net/ipv6/conf/lan0/accept_ra'], '2')
        self.assertEqual(values['net/ipv4/conf/all/src_valid_mark'], '0')
        self.assertNotIn('net/ipv6/conf/all/forwarding', host.sysctls('lan0'))
        self.assertNotIn('net/ipv6/conf/lan0/accept_ra', host.sysctls('lan0', True, True))

    def fixtures(self, overrides=None, command_overrides=None, which_missing=(), which_present=()):
        files = {
            '/etc/os-release': 'ID=ubuntu\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\n',
            '/proc/1/comm': 'systemd\n',
            '/proc/sys/kernel/osrelease': '7.0.0-generic',
            str(host.SYSCTL): host.sysctl_text('lan0'),
            str(host.NO_REBOOT_CONF): host.NO_REBOOT_BODY,
            '/usr/share/vpnc-scripts/vpnc-script': 'script',
            '/etc/ssl/certs/ca-certificates.crt': 'ca',
        }
        if 'tailscale' in which_present:
            files[str(host.TAILSCALE_SYSCTL)] = host.TAILSCALE_SYSCTL_BODY
            files[str(host.TAILSCALE_DROPIN)] = host.TAILSCALE_SERVICE_BODY
        files.update({'/proc/sys/' + key: value for key, value in host.sysctls('lan0').items()})
        files.update(overrides or {})
        commands = {
            ('uname', '-m'): (0, 'x86_64'),
            ('ip', '-j', '-4', 'address', 'show', 'dev', 'lan0'): (0, json.dumps([{
                'ifname': 'lan0',
                'addr_info': [{'local': '192.168.1.201', 'prefixlen': 24, 'valid_life_time': 4294967295}]}])),
            ('ip', '-j', '-4', 'address', 'show'): (0, json.dumps([
                {'ifname': 'lan0', 'addr_info': [{'local': '192.168.1.201', 'prefixlen': 24}]},
                {'ifname': 'wlp1s0', 'addr_info': [{'local': '192.168.2.201', 'prefixlen': 24}]},
            ])),
            ('ip', '-j', '-4', 'route', 'show', 'default'): (0, json.dumps([{
                'dev': 'lan0', 'gateway': '192.168.1.1'}])),
            ('resolvectl', 'dns'): (0, 'Global:\nLink 2 (lan0): 192.168.1.1 223.5.5.5\nLink 3 (wlp1s0):\n'),
            ('nft', '-j', 'list', 'tables'): (0, '{"nftables": []}'),
            ('systemctl', 'is-active', '--quiet', 'systemd-resolved'): (0, ''),
            ('systemctl', 'show', '-p', 'LoadState', '--value', *host.SLEEP_TARGETS):
                (0, 'masked\n' * len(host.SLEEP_TARGETS)),
        }
        commands.update(command_overrides or {})

        def execute(args, *_, **__):
            status, stdout = commands.get(tuple(args), (1, '') if args[0] == 'systemctl' else (0, ''))
            return types.SimpleNamespace(returncode=status, stdout=stdout)

        def which(name):
            if name in which_missing:
                return None
            if name in ('docker', 'tailscale') and name not in which_present:
                return None
            return '/usr/bin/' + name

        return (patch.object(host, 'read', side_effect=lambda path, default='': files.get(str(path), default)),
                patch.object(host, 'command', side_effect=execute),
                patch.object(host.shutil, 'which', side_effect=which),
                patch.object(host.pathlib.Path, 'exists', autospec=True,
                             side_effect=lambda path: str(path) == '/dev/net/tun' or str(path) in files))

    def check(self, **kwargs):
        contexts = self.fixtures(**kwargs)
        with contexts[0], contexts[1], contexts[2], contexts[3]:
            return host.inspect(INPUT)

    def test_ready_target_with_controlled_wifi_oob_leg_is_read_only_noop(self):
        contexts = self.fixtures()
        with contexts[0], contexts[1], contexts[2], contexts[3], patch.object(host, 'run') as run, \
                patch.object(host, 'write_owned') as write:
            self.assertTrue(host.inspect(INPUT)['ready'])
            self.assertTrue(host.apply(INPUT)['ready'])
            run.assert_not_called()
            write.assert_not_called()

    def test_precise_loop_checks_block_secondary_default_route_dns_or_same_subnet(self):
        # 1. Secondary default route on wlp1s0 -> routing loop blocker
        report = self.check(command_overrides={
            ('ip', '-j', '-4', 'route', 'show', 'default'): (0, json.dumps([
                {'dev': 'lan0', 'gateway': '192.168.1.1'},
                {'dev': 'wlp1s0', 'gateway': '192.168.2.1'},
            ])),
        })
        self.assertFalse(report['ready'])
        self.assertTrue(any('never-default' in b for b in report['blockers']))

        # 2. Secondary DNS on wlp1s0 -> DNS forwarding loop blocker
        report = self.check(command_overrides={
            ('resolvectl', 'dns'): (0, 'Link 2 (lan0): 192.168.1.1\nLink 3 (wlp1s0): 192.168.2.1\n'),
        })
        self.assertFalse(report['ready'])
        self.assertTrue(any('ignore-auto-dns' in b for b in report['blockers']))

        # 3. Same upstream subnet on wlp1s0 -> ARP flux blocker
        report = self.check(command_overrides={
            ('ip', '-j', '-4', 'address', 'show'): (0, json.dumps([
                {'ifname': 'lan0', 'addr_info': [{'local': '192.168.1.201', 'prefixlen': 24}]},
                {'ifname': 'wlp1s0', 'addr_info': [{'local': '192.168.1.55', 'prefixlen': 24}]},
            ])),
        })
        self.assertFalse(report['ready'])
        self.assertTrue(any('shares upstream subnet' in b for b in report['blockers']))

    def test_unmasked_sleep_targets_and_auto_reboot_are_reported_and_applied(self):
        report = self.check(
            overrides={str(host.NO_REBOOT_CONF): ''},
            command_overrides={('systemctl', 'show', '-p', 'LoadState', '--value', *host.SLEEP_TARGETS):
                               (0, 'loaded\n' * len(host.SLEEP_TARGETS))},
        )
        self.assertFalse(report['ready'])
        self.assertIn('Mask system sleep and suspend targets', report['changes'])
        self.assertIn('Disable unattended-upgrades automatic reboot', report['changes'])

    def test_networkd_ra_accepts_kernel_ra_zero_and_detects_missing_persistence(self):
        dropin = '/etc/systemd/network/10-netplan-uplink.network.d/90-home-gateway-uplink-ra.conf'
        state = {'NetworkFile': '/run/systemd/network/10-netplan-uplink.network',
                 'NetworkFileDropins': [dropin]}
        files = {dropin: host.UPLINK_RA,
                 str(host.SYSCTL): host.sysctl_text('lan0', True, True),
                 '/proc/sys/net/ipv6/conf/all/forwarding': '1',
                 '/proc/sys/net/ipv6/conf/lan0/accept_ra': '0'}
        commands = {('networkctl', 'status', '--json=short', 'lan0'): (0, json.dumps(state))}
        contexts = self.fixtures(files, commands, which_present=('tailscale',))
        with contexts[0], contexts[1], contexts[2], contexts[3], patch.object(host, 'run') as execute:
            self.assertTrue(host.inspect({**INPUT, 'tailscale_exit': True})['ready'])
            self.assertTrue(host.apply({**INPUT, 'tailscale_exit': True})['ready'])
            execute.assert_not_called()
        files[dropin] = '[Network]\nIPv6AcceptRA=no\n'
        contexts = self.fixtures(files, commands, which_present=('tailscale',))
        with contexts[0], contexts[1], contexts[2], contexts[3]:
            report = host.inspect({**INPUT, 'tailscale_exit': True})
            self.assertFalse(report['ready'])
            self.assertIn('Enable persistent uplink IPv6 router advertisements', report['changes'])

    def test_rejects_unsupported_system_and_network_conflicts(self):
        cases = [({'/proc/sys/kernel/osrelease': '6.6-microsoft-standard-WSL2'}, {}, 'WSL'),
                 ({'/etc/os-release': 'ID=debian\nVERSION_ID=12'}, {}, 'Ubuntu'),
                 ({'/etc/os-release': 'ID=ubuntu\nVERSION_ID="22.04"\n'}, {}, 'Ubuntu'),
                 ({'/etc/ufw/ufw.conf': 'ENABLED=yes\n'}, {}, 'UFW'),
                 ({}, {('nft', '-j', 'list', 'tables'): (0, '{"nftables":[{"table":{"family":"inet","name":"firewall"}}]}')}, 'Unmanaged'),
                 ({}, {('ip', '-j', '-4', 'address', 'show', 'dev', 'lan0'): (0, '[]')}, 'static LAN'),
                 ({}, {('ss', '-H', '-lntup'): (0, 'udp UNCONN 0 0 0.0.0.0:53 0.0.0.0:* users:(("dnsmasq"))')}, 'DNS service')]
        for files, commands, message in cases:
            with self.subTest(message=message):
                report = self.check(overrides=files, command_overrides=commands)
                self.assertFalse(report['ready'])
                self.assertTrue(any(message in item for item in report['blockers']))

    def test_docker_workload_firewall_tables_are_allowed_when_docker_is_present(self):
        tables = {'nftables': [{'table': {'family': 'ip', 'name': 'filter'}},
                               {'table': {'family': 'ip', 'name': 'nat'}}]}
        report = self.check(command_overrides={('nft', '-j', 'list', 'tables'): (0, json.dumps(tables))},
                            which_present=('docker',))
        self.assertTrue(report['ready'])
        report = self.check(command_overrides={('nft', '-j', 'list', 'tables'): (0, json.dumps(tables))})
        self.assertFalse(report['ready'])
        self.assertTrue(any('Unmanaged firewall' in item for item in report['blockers']))

    def test_unpinned_tailscale_tables_allow_ts_chains_and_reject_foreign_hooks_or_marks(self):
        entries = [{'chain': {'name': 'INPUT', 'hook': 'input', 'prio': 0, 'policy': 'accept'}},
                   {'chain': {'name': 'ts-input'}},
                   {'chain': {'name': 'ts-new-version-helper'}},
                   {'rule': {'chain': 'INPUT', 'expr': [{'counter': {'packets': 20, 'bytes': 1000}},
                                                        {'jump': {'target': 'ts-input'}}]}},
                   {'rule': {'chain': 'ts-new-version-helper', 'expr': [{'accept': None}]}}]
        commands = {('nft', '-j', 'list', 'tables'): (0, json.dumps({'nftables': [
                        {'table': {'family': 'ip', 'name': 'filter'}}]})),
                    ('nft', '-j', 'list', 'table', 'ip', 'filter'): (0, json.dumps({'nftables': entries})),
                    ('systemctl', 'show', '-p', 'Environment', '--value', 'tailscaled'):
                        (0, 'TS_DEBUG_FIREWALL_MODE=nftables')}
        self.assertTrue(self.check(command_overrides=commands, which_present=('tailscale',))['ready'])
        for foreign in ({'chain': {'name': 'other-manager'}},
                        {'rule': {'chain': 'INPUT', 'expr': [{'drop': None}]}},
                        {'chain': {'name': 'ts-input', 'hook': 'input', 'prio': -200, 'policy': 'drop'}},
                        {'set': {'name': 'foreign'}}):
            with self.subTest(foreign=foreign):
                changed = {**commands, ('nft', '-j', 'list', 'table', 'ip', 'filter'):
                           (0, json.dumps({'nftables': entries + [foreign]}))}
                self.assertFalse(self.check(command_overrides=changed, which_present=('tailscale',))['ready'])

        mangle_entries = [
            {'chain': {'name': 'PREROUTING', 'hook': 'prerouting', 'prio': -150, 'policy': 'accept'}},
            {'rule': {'chain': 'PREROUTING', 'expr': [
                {'match': {'op': 'in', 'left': {'ct': {'key': 'state'}}, 'right': ['established', 'related']}},
                {'mangle': {'key': {'meta': {'key': 'mark'}}, 'value': {'&': [{'ct': {'key': 'mark'}}, 0xff0000]}}},
            ]}},
        ]
        mangle_cmds = {
            ('nft', '-j', 'list', 'tables'): (0, '{"nftables":[{"table":{"family":"ip","name":"mangle"}}]}'),
            ('nft', '-j', 'list', 'table', 'ip', 'mangle'): (0, json.dumps({'nftables': mangle_entries})),
            ('systemctl', 'show', '-p', 'Environment', '--value', 'tailscaled'):
                (0, 'TS_DEBUG_FIREWALL_MODE=nftables'),
        }
        self.assertTrue(self.check(command_overrides=mangle_cmds, which_present=('tailscale',))['ready'])
        # Colliding with gateway mark bit 0x7001 must be rejected!
        mangle_entries[-1]['rule']['expr'][-1]['mangle']['value'] = {'&': [{'ct': {'key': 'mark'}}, 0xffff]}
        mangle_cmds[('nft', '-j', 'list', 'table', 'ip', 'mangle')] = (0, json.dumps({'nftables': mangle_entries}))
        self.assertFalse(self.check(command_overrides=mangle_cmds, which_present=('tailscale',))['ready'])

    def test_invalid_interface_is_rejected_before_any_host_command(self):
        with patch.object(host, 'command') as execute, self.assertRaises(ValueError):
            host.inspect({**INPUT, 'interface': 'eth0;reboot'})
        execute.assert_not_called()

    def test_sysctl_uses_the_actual_interface_including_vlan_names(self):
        text = host.sysctl_text('lan0.10')
        self.assertIn('net/ipv4/conf/lan0.10/rp_filter=0', text)
        self.assertNotIn('eth0', text)

    def test_blocked_preflight_does_not_decrypt_vpn_or_subscription_secrets(self):
        with patch.object(deploy.os, 'geteuid', return_value=1000), \
             patch.object(deploy, 'load_deployment', return_value={}), \
             patch.object(deploy, 'run_prepare', return_value={'ready': False, 'blockers': ['conflict']}), \
             patch.object(deploy, 'materialize') as materialize, \
             patch('sys.stdout', io.StringIO()), self.assertRaises(RuntimeError):
            deploy.run_deploy(ROOT, validate_only=True)
        materialize.assert_not_called()


if __name__ == '__main__':
    unittest.main()
