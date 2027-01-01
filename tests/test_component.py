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


class Process:
    pid = 123456
    returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        self.returncode = -15


class ComponentTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = pathlib.Path(self.directory)
        self.enterContext(patch.object(_config, 'DATA', self.root / 'data'))
        self.enterContext(patch.object(_config, 'RUN', self.root / 'run'))
        self.now = 0
        self.enterContext(patch.object(daemon.time, 'monotonic', side_effect=lambda: self.now))
        self.enterContext(patch.object(daemon, 'read_policy', return_value={'up': True}))
        self.save = self.enterContext(patch.object(daemon, 'save_json'))
        self.enterContext(patch.object(daemon.os, 'killpg'))
        self.enterContext(patch('builtins.print'))
        self.spawn = self.enterContext(patch.object(daemon.subprocess, 'Popen', side_effect=lambda *_, **__: Process()))
        self.vpn = daemon.Component('vpn', ['fake-openconnect'], 4, retry_delay=15,
                                    retry_max_delay=60, stable_reset_seconds=600)
        self.addCleanup(lambda: self.vpn.log.close() if self.vpn.log and not self.vpn.log.closed else None)

    def fail(self):
        self.vpn.process.returncode = 1
        self.vpn.poll()

    def reconnect(self, delay):
        self.fail()
        self.assertEqual(self.vpn.status()['retry_in_seconds'], delay)
        self.now += delay
        self.vpn.poll()

    def test_failures_back_off_then_stop_after_three_retries(self):
        self.vpn.poll()
        for delay in (15, 30, 60):
            self.reconnect(delay)
        self.fail()
        self.assertEqual(self.vpn.status()['state'], 'stopped')
        self.assertEqual(self.vpn.attempts, 4)
        self.now += 10000
        self.vpn.poll(healthy=True)
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(self.save.call_count, 4)
        self.assertFalse(self.save.call_args.args[1]['up'])

    def test_preconnect_probe_preserves_auth_budget_during_modem_reboot(self):
        online = {'reachable': False}
        gated = daemon.Component('vpn', ['fake-openconnect'], 4, retry_delay=15,
                                 retry_max_delay=60, preconnect=lambda: online['reachable'])
        self.addCleanup(lambda: gated.log.close() if gated.log and not gated.log.closed else None)
        for _ in range(40):
            gated.poll()
            self.assertEqual(gated.status()['state'], 'waiting-network')
            self.assertEqual(gated.attempts, 0)
            self.now += 5
        self.assertEqual(self.spawn.call_count, 0)
        online['reachable'] = True
        gated.poll()
        self.assertEqual(gated.status()['state'], 'running')
        self.assertEqual(gated.attempts, 1)
        self.assertEqual(self.spawn.call_count, 1)

    def test_retry_waits_for_the_deadline_and_reports_countdown(self):
        self.vpn.poll()
        self.fail()
        self.now = 14
        self.vpn.poll()
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.vpn.status()['retry_in_seconds'], 1)
        self.now = 15
        self.vpn.poll()
        self.assertEqual(self.spawn.call_count, 2)

    def test_stable_connected_session_replenishes_budget(self):
        self.vpn.poll()
        self.reconnect(15)
        self.vpn.poll(healthy=True)
        self.now += 599
        self.vpn.poll(healthy=True)
        self.assertEqual(self.vpn.attempts, 2)
        self.now += 1
        self.vpn.poll(healthy=True)
        self.assertEqual(self.vpn.attempts, 1)
        self.fail()
        self.assertEqual(self.vpn.status()['retry_in_seconds'], 15)

    def test_unhealthy_running_process_does_not_replenish_budget(self):
        self.vpn.poll()
        self.reconnect(15)
        self.now += 3600
        self.vpn.poll(healthy=False)
        self.assertEqual(self.vpn.attempts, 2)

    def test_uninterrupted_health_is_required_to_reset(self):
        self.vpn.poll()
        self.reconnect(15)
        self.vpn.poll(healthy=True)
        self.now += 599
        self.vpn.poll(healthy=False)
        self.now += 1
        self.vpn.poll(healthy=True)
        self.now += 599
        self.vpn.poll(healthy=True)
        self.assertEqual(self.vpn.attempts, 2)
        self.now += 1
        self.vpn.poll(healthy=True)
        self.assertEqual(self.vpn.attempts, 1)

    def test_manual_stop_remains_stopped_and_manual_retry_restores_budget(self):
        self.vpn.poll()
        self.vpn.disable()
        self.now += 10000
        self.vpn.poll(healthy=True)
        self.assertEqual(self.vpn.status()['state'], 'stopped')
        self.assertEqual(self.spawn.call_count, 1)
        self.vpn.retry()
        self.vpn.poll()
        self.assertEqual(self.vpn.status()['state'], 'running')
        self.assertEqual(self.vpn.attempts, 1)
        self.assertEqual(self.spawn.call_count, 2)

    def test_legacy_one_attempt_configuration_stays_finite(self):
        self.vpn.max_attempts = 1
        self.vpn.poll()
        self.fail()
        self.now += 10000
        self.vpn.poll()
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.vpn.status()['state'], 'stopped')

    def test_retry_policy_rejects_invalid_budgets_and_timing(self):
        for attempts in (0, -1, 21, '4'):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                daemon.Component('vpn', [], attempts)
        for timing in ({'retry_delay': 0}, {'retry_delay': 10, 'retry_max_delay': 5},
                       {'stable_reset_seconds': -1}):
            with self.subTest(timing=timing), self.assertRaises(ValueError):
                daemon.Component('vpn', [], 4, **timing)


class DnsSelfHealingTests(unittest.TestCase):
    def test_systemd_resolved_restart_reapplies_vpn_split_dns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            now = {'t': 100.0}
            pids = iter(['1001', '1001', '2002', '2002'])
            calls = []
            policy = {'up': True, 'dns': ['10.2.1.1'], 'domains': ['corp.internal']}
            sync = daemon.DnsSynchronizer('vpn0')
            with patch.object(_config, 'RUN', root), \
                 patch.object(daemon.time, 'monotonic', side_effect=lambda: now['t']), \
                 patch.object(daemon.pathlib.Path, 'exists', return_value=True), \
                 patch.object(sync, '_resolved_stub_wedged', return_value=False), \
                 patch.object(sync, '_current_resolved_pid', side_effect=lambda: next(pids)), \
                 patch.object(daemon, 'run', side_effect=lambda args, **_: calls.append(args) or types.SimpleNamespace(returncode=0)):
                sync.poll(policy)
                self.assertIn(['resolvectl', 'dns', 'vpn0', '10.2.1.1'], calls)
                calls.clear()
                now['t'] += 5.0
                sync.poll(policy)
                self.assertEqual(calls, [])
                now['t'] += 15.0  # Triggers PID check -> sees new MainPID 2002 after apt restart!
                sync.poll(policy)
                self.assertIn(['resolvectl', 'dns', 'vpn0', '10.2.1.1'], calls)
                self.assertIn(['resolvectl', 'domain', 'vpn0', '~corp.internal'], calls)

    def test_wedged_resolved_tcp_stub_restarts_resolved_and_filters_public_vpn_dns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            tcp_proc = root / 'proc_net_tcp'
            tcp_proc.write_text(
                '  sl  local_address rem_address   st tx_queue rx_queue\n'
                '   1: 3500007F:0035 00000000:0000 0A 00000000:00001001 00:00000000\n'
            )
            self.assertTrue(daemon.DnsSynchronizer._resolved_stub_wedged(tcp_proc))
            calls = []
            policy = {'up': True, 'prefixes': ['10.2.8.230/31'],
                      'dns': ['10.2.8.230', '223.5.5.5'], 'domains': ['corp.internal']}
            sync = daemon.DnsSynchronizer('vpn0')
            with patch.object(_config, 'RUN', root), \
                 patch.object(daemon.time, 'monotonic', return_value=100.0), \
                 patch.object(daemon.pathlib.Path, 'exists', return_value=True), \
                 patch.object(sync, '_resolved_stub_wedged', return_value=True), \
                 patch.object(sync, '_current_resolved_pid', return_value='3003'), \
                 patch.object(daemon, 'run', side_effect=lambda args, **_: calls.append(args) or types.SimpleNamespace(returncode=0)), \
                 patch('builtins.print'):
                sync.poll(policy)
                self.assertIn(['systemctl', 'restart', 'systemd-resolved'], calls)
                self.assertIn(['resolvectl', 'dns', 'vpn0', '10.2.8.230'], calls)
                self.assertNotIn(['resolvectl', 'dns', 'vpn0', '10.2.8.230', '223.5.5.5'], calls)

    def test_ipv4_dns_filter_synthesizes_nodata_and_relays_ipv4_over_udp_and_tcp(self):
        import socket
        import threading

        def make_query(txid, qname, qtype):
            labels = b''.join(bytes([len(p)]) + p.encode() for p in qname.split('.')) + b'\x00'
            return txid + b'\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00' + labels + qtype.to_bytes(2, 'big') + b'\x00\x01'

        up_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        up_udp.bind(('127.0.0.1', 0))
        up_port = up_udp.getsockname()[1]
        up_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        up_tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        up_tcp.bind(('127.0.0.1', up_port))
        up_tcp.listen(8)
        running = {'on': True}
        upstream_hits = []

        def fake_reply(pkt):
            upstream_hits.append(int.from_bytes(pkt[-4:-2], 'big'))
            return (pkt[:2] + b'\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00' + pkt[12:]
                    + b'\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\x7b\xcf\xd1\x85')

        def serve_udp():
            up_udp.settimeout(0.2)
            while running['on']:
                try:
                    data, cli = up_udp.recvfrom(4096)
                    up_udp.sendto(fake_reply(data), cli)
                except OSError:
                    pass

        def serve_tcp():
            up_tcp.settimeout(0.2)
            while running['on']:
                try:
                    c, _ = up_tcp.accept()
                    c.settimeout(1.0)
                    while True:
                        h = c.recv(2)
                        if not h:
                            break
                        body = c.recv(int.from_bytes(h, 'big'))
                        rep = fake_reply(body)
                        c.sendall(len(rep).to_bytes(2, 'big') + rep)
                    c.close()
                except OSError:
                    pass

        threading.Thread(target=serve_udp, daemon=True).start()
        threading.Thread(target=serve_tcp, daemon=True).start()

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(('127.0.0.1', 0))
        filter_port = probe.getsockname()[1]
        probe.close()

        dns_filter = daemon.Ipv4DnsFilter(('127.0.0.1',), port=filter_port,
                                          upstream=('127.0.0.1', up_port), mark=None)
        dns_filter.start()
        try:
            # UDP AAAA -> synthesized NODATA without hitting upstream
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2.0)
            s.sendto(make_query(b'\x11\x11', 'pay.xiaojukeji.com', 28), ('127.0.0.1', filter_port))
            r_aaaa, _ = s.recvfrom(4096)
            self.assertEqual(int.from_bytes(r_aaaa[6:8], 'big'), 0)
            # UDP A -> relayed to upstream
            s.sendto(make_query(b'\x22\x22', 'pay.xiaojukeji.com', 1), ('127.0.0.1', filter_port))
            r_a, _ = s.recvfrom(4096)
            self.assertEqual(int.from_bytes(r_a[6:8], 'big'), 1)
            s.close()

            # TCP pipelined: HTTPS(65) NODATA + A(1) upstream relay on one TCP stream
            ts = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ts.settimeout(2.0)
            ts.connect(('127.0.0.1', filter_port))
            for tx, qt, expected_an in ((b'\x33\x33', 65, 0), (b'\x44\x44', 1, 1)):
                q = make_query(tx, 'pay.xiaojukeji.com', qt)
                ts.sendall(len(q).to_bytes(2, 'big') + q)
                rlen = int.from_bytes(daemon.Ipv4DnsFilter._recv_exact(ts, 2), 'big')
                resp = daemon.Ipv4DnsFilter._recv_exact(ts, rlen)
                self.assertEqual(resp[:2], tx)
                self.assertEqual(int.from_bytes(resp[6:8], 'big'), expected_an)
            ts.close()
            self.assertEqual(upstream_hits, [1, 1])
        finally:
            dns_filter.stop()
            running['on'] = False
            up_udp.close()
            up_tcp.close()


if __name__ == '__main__':
    unittest.main()
