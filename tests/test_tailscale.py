import pathlib
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gateway import config as _config
from gateway import daemon
from gateway import prepare as host
from gateway.network import advertised_prefixes, corporate_dns, desired_routes


class PushedRouteTests(unittest.TestCase):
    def test_publication_stops_after_four_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            follower = daemon.TailscaleFollower()
            now = {'t': 0}
            saved = []
            with patch.object(_config, 'RUN', pathlib.Path(directory)), \
                 patch.object(daemon, 'read_policy', return_value={'prefixes': ['10.2.0.0/16']}), \
                 patch.object(follower, 'preferences', return_value={'AdvertiseRoutes': ['0.0.0.0/0', '::/0']}), \
                 patch.object(daemon.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1)) as run, \
                 patch.object(daemon.time, 'monotonic', side_effect=lambda: now['t']), \
                 patch.object(daemon, 'save_json', side_effect=lambda p, v: saved.append(v)), \
                 patch('builtins.print'):
                for _ in range(7):
                    follower.step()
                    now['t'] += 100
            self.assertEqual(run.call_count, 4)
            self.assertEqual(saved[-1]['state'], 'exhausted')

    def test_corporate_destinations_are_retained_while_public_fallback_dns_is_excluded(self):
        policy = {'up': False, 'prefixes': ['10.2.0.0/16', '10.2.1.1/32', '203.0.113.0/24'],
                  'dns': ['10.2.1.2', '10.3.1.2', '203.0.113.53', '223.5.5.5', '8.8.8.8']}
        self.assertEqual(corporate_dns(policy['prefixes'], policy['dns']),
                         ['10.2.1.2', '10.3.1.2', '203.0.113.53'])
        self.assertEqual(advertised_prefixes(policy),
                         ['10.2.0.0/16', '10.3.1.2/32', '203.0.113.0/24'])

    def test_exit_withdrawal_also_withdraws_pushed_routes(self):
        policy = {'prefixes': ['10.2.0.0/16']}
        self.assertEqual(desired_routes(policy, {'AdvertiseRoutes': ['0.0.0.0/0', '::/0']}), ['10.2.0.0/16'])
        self.assertEqual(desired_routes(policy, {'AdvertiseRoutes': ['10.2.0.0/16']}), [])

    def test_changed_vpn_policy_replaces_old_prefixes_without_manual_configuration(self):
        prefs = {'AdvertiseRoutes': ['0.0.0.0/0', '::/0', '10.2.0.0/16']}
        self.assertEqual(desired_routes({'prefixes': ['172.20.1.0/24']}, prefs), ['172.20.1.0/24'])

    def test_default_and_tailnet_overlaps_are_rejected(self):
        for value in ('0.0.0.0/0', '100.64.0.0/10', '100.125.250.37/32', '100.0.0.0/8'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                advertised_prefixes({'prefixes': [value]})


class TailscaleCompatibilityTests(unittest.TestCase):
    def test_prepare_refuses_to_overwrite_conflicting_tailscale_sysctl(self):
        from test_hosts import HostTests
        case = HostTests('test_ready_target_with_controlled_wifi_oob_leg_is_read_only_noop')
        report = case.check(
            overrides={str(host.TAILSCALE_SYSCTL): 'unrelated configuration\n'},
            which_present=('tailscale',),
        )
        self.assertFalse(report['ready'])
        self.assertTrue(any('Tailscale compatibility sysctl' in b for b in report['blockers']))


if __name__ == '__main__':
    unittest.main()
