import copy
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'image'))
import diagnostics
import network
from configuration import render_mihomo
from firewall import render_base
from ingress import direct_socks_listener


def config():
    return {'network': {'interface': 'eth0', 'address': '192.168.1.201/24',
                        'clients': ['192.168.1.0/24'], 'tailscale_exit': True},
            'clash': {'enabled': True, 'direct_socks': {'enabled': True, 'port': 17890}},
            'vpn': {'enabled': False}, 'mihomo': {'external-controller': '127.0.0.1:9090',
                                               'rules': ['MATCH,REJECT']}}


class DirectSocksTests(unittest.TestCase):
    def test_dedicated_listener_forces_direct_even_when_all_rules_reject(self):
        value = config()
        value['mihomo']['listeners'] = [{'name': 'unmanaged', 'type': 'http', 'port': 9999}]
        original = copy.deepcopy(value)
        generated = render_mihomo(value)
        self.assertEqual(generated['rules'], ['MATCH,REJECT'])
        self.assertEqual(generated['listeners'], [{'name': 'direct-socks', 'type': 'socks',
                         'listen': '192.168.1.201', 'port': 17890, 'udp': True, 'proxy': 'DIRECT'}])
        self.assertFalse(generated['allow-lan'])
        self.assertEqual(generated['bind-address'], '127.0.0.1')
        self.assertEqual(value, original)

    def test_default_and_disabled_components_do_not_open_any_listener(self):
        value = config()
        for options in ({}, {'direct_socks': {'enabled': False}}, {'enabled': False, 'direct_socks': {'enabled': True}}):
            with self.subTest(options=options):
                value['clash'] = options
                self.assertIsNone(direct_socks_listener(value))
                self.assertNotIn('listeners', render_mihomo(value))
                self.assertNotIn('direct_socks_guard', render_base(value, {}))

    def test_bad_settings_fail_before_any_kernel_write(self):
        for options in (True, {'enabled': 'true'}, *({'enabled': True, 'port': p} for p in
                       (True, '17890', 0, 22, 65536, 7893, 7897, 9090))):
            with self.subTest(options=options):
                value = config()
                value['clash']['direct_socks'] = options
                with patch.object(network, 'run') as execute, self.assertRaises(ValueError):
                    network.apply_base(value, {})
                execute.assert_not_called()
        value = config()
        value['network'].pop('address')
        with self.assertRaisesRegex(ValueError, 'LAN address'):
            direct_socks_listener(value)

    def test_tcp_and_udp_require_localhost_or_trusted_lan_ingress(self):
        body = render_base(config(), {})
        guard = body.split('chain direct_socks_guard')[1].split('chain forward_guard')[0]
        self.assertIn('ip daddr 192.168.1.201 meta l4proto { tcp, udp } th dport 17890 iifname "lo" accept', guard)
        self.assertIn('th dport 17890 iifname "eth0" ip saddr @clients accept', guard)
        self.assertIn('th dport 17890 counter reject', guard)
        self.assertNotIn('tailscale0', guard)

    def test_health_requires_both_sockets_at_the_exact_bound_address(self):
        # /proc encodes IPv4 bytes in host byte order; 17890 is 0x45E2.
        tcp = 'header\n0: C901A8C0:45E2 00000000:0000 0A\n'
        udp = 'header\n0: C901A8C0:45E2 00000000:0000 07\n'
        for tcp_rows, udp_rows, ready in ((tcp, udp, True), (tcp, 'header\n', False),
                (tcp.replace('C901A8C0', '00000000'), udp, False),
                (tcp.replace('0A', '01'), udp, False)):
            with self.subTest(ready=ready), patch.object(pathlib.Path, 'read_text', autospec=True,
                    side_effect=lambda path: tcp_rows if path.name == 'tcp' else udp_rows):
                self.assertEqual(diagnostics.direct_socks_status(config())['ready'], ready)


if __name__ == '__main__':
    unittest.main()
