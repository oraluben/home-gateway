import copy
import json
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import network

RULE = {'priority': 17001, 'src': 'all', 'fwmark': '0x7001', 'table': '17001'}
ROUTE = {'type': 'local', 'dst': 'default', 'dev': 'lo', 'table': 17001, 'scope': 'host'}
READ_RULES = ['ip', '-j', '-4', 'rule', 'show']
READ_ROUTES = ['ip', '-j', '-4', 'route', 'show', 'table', 'all']
ADD_RULE = ['ip', '-4', 'rule', 'add', 'priority', '17001', 'fwmark', '0x7001', 'lookup', '17001']
ADD_ROUTE = ['ip', '-4', 'route', 'replace', 'local', '0.0.0.0/0', 'dev', 'lo', 'table', '17001']


class ProxyRoutingTests(unittest.TestCase):
    def test_proxy_mark_and_cleanup_do_not_touch_tailscale_reserved_bits(self):
        self.assertEqual(int(network.MARK, 0) & 0xff0000, 0)
        with patch.object(network, 'run') as run:
            network.proxy_off()
        for mark in (network.MARK, '0x17001'):
            run.assert_any_call(['ip', '-4', 'rule', 'del', 'priority', '17001', 'fwmark', mark,
                                 'lookup', '17001'], check=False)

    def inspect(self, rules=None, routes=None, repair=False):
        values = {tuple(READ_RULES): [copy.deepcopy(RULE)] if rules is None else rules,
                  tuple(READ_ROUTES): [copy.deepcopy(ROUTE)] if routes is None else routes}
        mutations = []

        def execute(args, **_):
            if tuple(args) in values:
                return types.SimpleNamespace(stdout=json.dumps(values[tuple(args)]), returncode=0)
            mutations.append(args)
            return types.SimpleNamespace(stdout='', returncode=0)

        with patch.object(network, 'run', side_effect=execute):
            result = network.ensure_proxy_routing() if repair else network.proxy_routing_status()
        return result, mutations

    def test_healthy_routing_is_a_read_only_noop(self):
        changed, mutations = self.inspect(repair=True)
        self.assertFalse(changed)
        self.assertEqual(mutations, [])
        status, _ = self.inspect()
        self.assertTrue(status['ready'])

    def test_network_service_deleting_rule_is_detected_and_repaired(self):
        status, _ = self.inspect(rules=[])
        self.assertFalse(status['ready'])
        self.assertFalse(status['rule_present'])
        self.assertTrue(status['local_route_present'])
        changed, mutations = self.inspect(rules=[], repair=True)
        self.assertTrue(changed)
        self.assertEqual(mutations, [ADD_RULE])

    def test_missing_table_and_rule_restore_route_before_rule(self):
        changed, mutations = self.inspect(rules=[], routes=[], repair=True)
        self.assertTrue(changed)
        self.assertEqual(mutations, [ADD_ROUTE, ADD_RULE])

    def test_missing_route_does_not_duplicate_existing_rule(self):
        changed, mutations = self.inspect(routes=[], repair=True)
        self.assertTrue(changed)
        self.assertEqual(mutations, [ADD_ROUTE])

    def test_unrelated_or_incomplete_routes_do_not_count_as_ready(self):
        cases = [{'table': 'local'}, {'dev': 'eth0'}, {'type': 'unicast'},
                 {'dst': '8.8.8.8/32'}]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                status, _ = self.inspect(routes=[{**ROUTE, **overrides}])
                self.assertFalse(status['ready'])

    def test_decimal_mark_numeric_table_and_full_mask_are_accepted(self):
        status, _ = self.inspect(rules=[{**RULE, 'fwmark': int(network.MARK, 0),
                                        'fwmask': '0xffffffff', 'table': 17001}])
        self.assertTrue(status['ready'])

    def test_priority_collision_is_reported_without_overwriting_other_rules(self):
        cases = [{'fwmark': '0x42'}, {'table': 'main'}, {'src': '192.168.1.2'},
                 {'fwmask': '0xff'}, {'iif': 'eth0'}, {'not': True}]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                rules = [{**RULE, **overrides}]
                status, mutations = self.inspect(rules=rules)
                self.assertFalse(status['ready'])
                self.assertTrue(status['priority_conflict'])
                self.assertEqual(mutations, [])
                with self.assertRaisesRegex(RuntimeError, 'occupied'):
                    self.inspect(rules=rules, repair=True)
        status, _ = self.inspect(rules=[RULE, {**RULE, 'fwmark': '0x42'}])
        self.assertFalse(status['ready'])
        self.assertTrue(status['priority_conflict'])

    def test_failed_kernel_inspection_never_reports_healthy(self):
        with patch.object(network, 'run', side_effect=subprocess.CalledProcessError(1, READ_RULES)):
            with self.assertRaises(subprocess.CalledProcessError):
                network.proxy_routing_status()


class FirewallAndResolvedTests(unittest.TestCase):
    def config(self, enabled=False, controller='0.0.0.0:9090'):
        return {'network': {'interface': 'lan0', 'address': '192.168.1.201/24',
                            'lan_service_ports': [3425, 3430],
                            'clients': ['192.168.1.0/24', '192.168.2.0/24'],
                            'tailscale_exit': enabled},
                'vpn': {'interface': 'vpn0'},
                'mihomo': {'external-controller': controller, 'secret': 'test-key'}}

    def rules(self, operation, enabled=False, controller='0.0.0.0:9090'):
        with patch.object(network, 'replace_table') as replace, patch.object(network, 'ensure_proxy_routing'):
            operation(self.config(enabled, controller),
                      {'prefixes': ['10.2.0.0/16'], 'dns': ['10.2.1.1'], 'up': False})
        return replace.call_args.args[1]

    def test_base_firewall_guards_vpn_input_host_output_and_clamps_vpn_mss(self):
        body = self.rules(network.apply_base, False)
        self.assertIn('iifname "vpn0" ct state { established, related } accept', body)
        self.assertIn('iifname "vpn0" counter reject', body)
        self.assertIn('iifname != "vpn0" ip saddr @clients tcp dport { 3425, 3430, 9090 } accept', body)
        self.assertIn('iifname "tailscale0" ip saddr 100.64.0.0/10 tcp dport { 3425, 3430, 9090 } accept', body)
        self.assertIn('oifname "vpn0" tcp flags syn / syn,rst tcp option maxseg size set rt mtu', body)
        self.assertIn('iifname "vpn0" tcp flags syn / syn,rst tcp option maxseg size set rt mtu', body)
        self.assertIn('chain output_guard', body)
        self.assertIn('ip daddr @corporate oifname != { "vpn0", "lo" } counter reject', body)
        self.assertNotIn('10.0.0.0/8', body)

    def test_remote_corporate_protection_survives_vpn_down_and_is_scoped_to_tailscale(self):
        with patch.object(network, 'tailscale_udp_port', return_value=41641):
            body = self.rules(network.apply_base, True)
        self.assertIn('iifname "tailscale0" ip saddr 100.64.0.0/10 ip daddr @corporate oifname != "vpn0" counter reject', body)
        self.assertIn('iifname "tailscale0" ip saddr 100.64.0.0/10 oifname { "lan0", "vpn0" } counter masquerade', body)
        self.assertIn('iifname "tailscale0" meta nfproto ipv6 meta l4proto tcp counter reject with tcp reset', body)
        self.assertIn('iifname "tailscale0" meta nfproto ipv6 counter reject with icmpv6 type admin-prohibited', body)
        self.assertIn('oifname "tailscale0" tcp flags syn / syn,rst tcp option maxseg size set rt mtu', body)
        self.assertIn('iifname "tailscale0" tcp flags syn / syn,rst tcp option maxseg size set rt mtu', body)
        self.assertIn('meta nfproto ipv6 udp dport 41641 counter drop', body)
        self.assertIn('meta nfproto ipv6 udp sport 41641 counter reject with icmpv6 type admin-prohibited', body)
        self.assertIn('meta l4proto { tcp, udp } th dport 1053 counter reject', body)

    def test_tailscale_udp_port_and_udp_gro_tuning_follow_exit_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            defaults = pathlib.Path(directory) / 'tailscaled'
            defaults.write_text('# comment\nPORT="41999"\n')
            self.assertEqual(network.tailscale_udp_port(defaults), 41999)
            defaults.write_text('PORT="invalid"\n')
            self.assertEqual(network.tailscale_udp_port(defaults), 41641)
        calls = []
        with patch.object(network.shutil, 'which', return_value='/usr/sbin/ethtool'), \
             patch.object(network, 'run', side_effect=lambda args, **_: calls.append(args) or types.SimpleNamespace(returncode=0)):
            self.assertFalse(network.configure_udp_gro(self.config(False)))
            self.assertEqual(calls, [])
            self.assertTrue(network.configure_udp_gro(self.config(True)))
            self.assertEqual(calls, [['ethtool', '-K', 'lan0', 'rx-udp-gro-forwarding', 'on', 'rx-gro-list', 'off']])

    def test_remote_proxy_capture_excludes_local_and_corporate_destinations_before_tproxy(self):
        body = self.rules(network.proxy_on, True)
        self.assertIn('iifname "tailscale0" ip saddr 100.64.0.0/10 counter jump proxy', body)
        self.assertIn('ip daddr 192.168.1.201 udp dport 53 counter dnat ip to 192.168.1.201:1053', body)
        self.assertIn('ip daddr 127.0.0.53 meta mark != 0x7053 udp dport 53 counter dnat ip to 127.0.0.1:1053', body)
        for exception in ('fib daddr type local return', 'ip daddr @corporate return', '100.64.0.0/10', 'th dport { 53, 1053 } return'):
            self.assertLess(body.index(exception), body.index('tproxy ip'))
        self.assertIn('iifname "lan0" ip saddr @clients jump proxy', body)

    def test_synthesize_ipv4_only_nodata_strips_aaaa_and_https_while_forwarding_a(self):
        def query(qname, qtype, ar_opt=b''):
            labels = b''.join(bytes([len(p)]) + p.encode() for p in qname.split('.')) + b'\x00'
            arcount = 1 if ar_opt else 0
            return (b'\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00'
                    + arcount.to_bytes(2, 'big') + labels + qtype.to_bytes(2, 'big') + b'\x00\x01' + ar_opt)

        self.assertIsNone(network.synthesize_ipv4_only_nodata(query('pay.xiaojukeji.com', 1)))
        for qtype in (28, 65):
            edns_opt = b'\x00\x00\x29\x04\xd0\x00\x00\x00\x00\x00\x00'
            reply = network.synthesize_ipv4_only_nodata(query('pay.xiaojukeji.com', qtype, edns_opt))
            self.assertIsNotNone(reply)
            self.assertEqual(reply[:2], b'\xab\xcd')
            self.assertEqual(reply[3] & 0x0f, 0)  # RCODE = NOERROR
            self.assertEqual(int.from_bytes(reply[4:6], 'big'), 1)  # QDCOUNT = 1
            self.assertEqual(int.from_bytes(reply[6:8], 'big'), 0)  # ANCOUNT = 0
            self.assertEqual(int.from_bytes(reply[10:12], 'big'), 0)  # ARCOUNT = 0

    def test_remote_ingress_is_optional_and_rejects_string_boolean(self):
        self.assertNotIn('tailscale0', self.rules(network.proxy_on, False))
        with self.assertRaises(ValueError):
            network.tailscale_exit_enabled(self.config('false'))

    def test_configure_resolved_uses_static_config_address_without_requiring_carrier(self):
        with tempfile.TemporaryDirectory() as directory:
            dropin = pathlib.Path(directory) / '90-home-gateway.conf'
            calls = []
            with patch.object(network, 'run', side_effect=lambda args, **_: calls.append(args) or types.SimpleNamespace(returncode=0)):
                network.configure_resolved(self.config(), dropin=dropin)
                self.assertIn('DNSStubListenerExtra=192.168.1.201', dropin.read_text())
                self.assertIn(['systemctl', 'restart', 'systemd-resolved'], calls)
                calls.clear()
                # Second call when unchanged and active does not pointlessly restart systemd-resolved.
                network.configure_resolved(self.config(), dropin=dropin)
                self.assertNotIn(['systemctl', 'restart', 'systemd-resolved'], calls)


if __name__ == '__main__':
    unittest.main()
