"""Unified native gateway supervisor: Mihomo, OpenConnect, Usage, DNS, and Tailscale routes."""
import argparse
import concurrent.futures
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import yaml

try:
    from . import config as _config
    from .network import (DNS_BYPASS_MARK, DNS_FILTER_PORT, apply_base, configure_resolved,
                          configure_udp_gro, corporate_dns, desired_routes, ensure_proxy_routing,
                          proxy_off, proxy_on, read_policy, resolve_lan_address, run, save_json,
                          synthesize_ipv4_only_nodata)
except ImportError:
    import config as _config
    from network import (DNS_BYPASS_MARK, DNS_FILTER_PORT, apply_base, configure_resolved,
                         configure_udp_gro, corporate_dns, desired_routes, ensure_proxy_routing,
                         proxy_off, proxy_on, read_policy, resolve_lan_address, run, save_json,
                         synthesize_ipv4_only_nodata)


def tcp_reachable(server, default_port=443, timeout=3.0):
    target = server if '://' in server else 'https://' + server
    parsed = urllib.parse.urlsplit(target)
    host = parsed.hostname or server
    port = parsed.port or default_port
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Component:
    """Finite process retries; a stable session replenishes budget, preconnect skips offline churn."""

    def __init__(self, name, command, max_attempts, password=None, *,
                 retry_delay=5, retry_max_delay=5, stable_reset_seconds=0, preconnect=None, env=None):
        if not isinstance(max_attempts, int) or not 1 <= max_attempts <= 20:
            raise ValueError('Component attempts must be between 1 and 20')
        if not 0 < retry_delay <= retry_max_delay or stable_reset_seconds < 0:
            raise ValueError('Invalid component retry timing')
        self.name, self.command = name, command
        self.max_attempts, self.password = max_attempts, password
        self.retry_delay, self.retry_max_delay = retry_delay, retry_max_delay
        self.stable_reset_seconds = stable_reset_seconds
        self.preconnect = preconnect
        self.env = env
        self.process, self.log = None, None
        self.attempts, self.next_attempt, self.last_exit = 0, 0, None
        self.healthy_since = None
        self.waiting_network = False

    def poll(self, healthy=False):
        now = time.monotonic()
        if self.process and self.process.poll() is not None:
            self.last_exit = self.process.returncode
            self.process = None
            self.log.write(f'\n[{time.strftime("%Y-%m-%dT%H:%M:%S%z")}] '
                           f'{self.name}: exited with {self.last_exit}\n'.encode())
            self.log.close()
            self.healthy_since = None
            delay = min(self.retry_delay * 2 ** (self.attempts - 1), self.retry_max_delay)
            self.next_attempt = now + delay
            print(f'{self.name}: exited with {self.last_exit}; '
                  f'attempt {self.attempts}/{self.max_attempts}', flush=True)
            if self.name == 'vpn':
                self._vpn_down()
        if self.process:
            self.waiting_network = False
            if not healthy:
                self.healthy_since = None
            elif self.healthy_since is None:
                self.healthy_since = now
            elif (self.stable_reset_seconds
                  and now - self.healthy_since >= self.stable_reset_seconds
                  and self.attempts > 1):
                self.attempts = 1
                print(f'{self.name}: retry budget restored after a stable session', flush=True)
        if not self.process and self.attempts < self.max_attempts and now >= self.next_attempt:
            if self.preconnect is not None and not self.preconnect():
                self.waiting_network = True
                self.next_attempt = now + 5
                return
            self.waiting_network = False
            logs = _config.DATA / 'logs'
            logs.mkdir(parents=True, exist_ok=True)
            self.log = (logs / (self.name + '.log')).open('ab', buffering=0)
            self.attempts += 1
            self.log.write(f'\n[{time.strftime("%Y-%m-%dT%H:%M:%S%z")}] '
                           f'{self.name}: starting attempt {self.attempts}/{self.max_attempts}\n'.encode())
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE if self.password else subprocess.DEVNULL,
                stdout=self.log, stderr=self.log, start_new_session=True,
                env=self.env,
            )
            if self.password:
                self.process.stdin.write((self.password.read_text().rstrip('\r\n') + '\n').encode())
                self.process.stdin.close()
            print(f'{self.name}: started, attempt {self.attempts}/{self.max_attempts}', flush=True)

    def status(self):
        if self.process:
            state = 'running'
        elif self.attempts >= self.max_attempts:
            state = 'stopped'
        elif self.waiting_network:
            state = 'waiting-network'
        else:
            state = 'retry-wait'
        return {
            'state': state, 'attempts': self.attempts, 'max_attempts': self.max_attempts,
            'pid': self.process.pid if self.process else None,
            'last_exit': self.last_exit,
            'retry_in_seconds': (max(0, round(self.next_attempt - time.monotonic(), 1))
                                 if state in ('retry-wait', 'waiting-network') else None),
        }

    def _vpn_down(self):
        policy = read_policy()
        policy['up'] = False
        save_json(_config.DATA / 'vpn-policy.json', policy)

    def stop(self):
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        if self.log and not self.log.closed:
            self.log.close()
        self.process = None
        self.healthy_since = None
        self.waiting_network = False
        if self.name == 'vpn':
            self._vpn_down()

    def disable(self):
        self.stop()
        self.attempts = self.max_attempts

    def retry(self):
        self.stop()
        self.attempts, self.next_attempt, self.last_exit = 0, 0, None


class Ipv4DnsFilter:
    """Synthesize RFC 4074 NODATA for AAAA/HTTPS queries and relay other DNS to systemd-resolved."""

    SO_MARK = getattr(socket, 'SO_MARK', 36)
    IP_FREEBIND = getattr(socket, 'IP_FREEBIND', 15)

    def __init__(self, addresses, port=DNS_FILTER_PORT, upstream=('127.0.0.53', 53),
                 mark=DNS_BYPASS_MARK):
        self.addresses = tuple(dict.fromkeys(addresses))
        self.port = port
        self.upstream = upstream
        self.mark = mark
        self.sockets = []
        self.pool = None
        self.running = False

    def _mark_socket(self, sock):
        if self.mark is not None:
            sock.setsockopt(socket.SOL_SOCKET, self.SO_MARK, self.mark)

    @staticmethod
    def _recv_exact(sock, length):
        chunks = bytearray()
        while len(chunks) < length:
            part = sock.recv(length - len(chunks))
            if not part:
                return None
            chunks.extend(part)
        return bytes(chunks)

    def _forward_udp(self, listener, payload, client):
        up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._mark_socket(up)
            up.settimeout(4.0)
            up.sendto(payload, self.upstream)
            reply, _ = up.recvfrom(65535)
            listener.sendto(reply, client)
        except OSError:
            pass
        finally:
            up.close()

    def _udp_loop(self, listener):
        while self.running:
            try:
                payload, client = listener.recvfrom(65535)
            except TimeoutError:
                continue
            except OSError:
                if not self.running:
                    break
                continue
            nodata = synthesize_ipv4_only_nodata(payload)
            if nodata is not None:
                try:
                    listener.sendto(nodata, client)
                except OSError:
                    pass
                continue
            try:
                self.pool.submit(self._forward_udp, listener, payload, client)
            except RuntimeError:
                break

    def _handle_tcp(self, conn):
        up = None
        try:
            conn.settimeout(4.0)
            while self.running:
                header = self._recv_exact(conn, 2)
                if not header:
                    break
                size = int.from_bytes(header, 'big')
                if size == 0:
                    break
                payload = self._recv_exact(conn, size)
                if payload is None:
                    break
                nodata = synthesize_ipv4_only_nodata(payload)
                if nodata is not None:
                    conn.sendall(len(nodata).to_bytes(2, 'big') + nodata)
                    continue
                if up is None:
                    up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    self._mark_socket(up)
                    up.settimeout(4.0)
                    up.connect(self.upstream)
                up.sendall(header + payload)
                rheader = self._recv_exact(up, 2)
                if not rheader:
                    break
                rbody = self._recv_exact(up, int.from_bytes(rheader, 'big'))
                if rbody is None:
                    break
                conn.sendall(rheader + rbody)
        except OSError:
            pass
        finally:
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def _tcp_loop(self, listener):
        while self.running:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if not self.running:
                    break
                continue
            try:
                self.pool.submit(self._handle_tcp, conn)
            except RuntimeError:
                conn.close()
                break

    def start(self):
        if self.running:
            return
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=64, thread_name_prefix='dns-v4')
        self.running = True
        try:
            for address in self.addresses:
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if not address.startswith('127.'):
                    udp.setsockopt(socket.IPPROTO_IP, self.IP_FREEBIND, 1)
                udp.bind((address, self.port))
                udp.settimeout(0.5)
                self.sockets.append(udp)

                tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if not address.startswith('127.'):
                    tcp.setsockopt(socket.IPPROTO_IP, self.IP_FREEBIND, 1)
                tcp.bind((address, self.port))
                tcp.listen(256)
                tcp.settimeout(0.5)
                self.sockets.append(tcp)

                threading.Thread(target=self._udp_loop, args=(udp,), daemon=True).start()
                threading.Thread(target=self._tcp_loop, args=(tcp,), daemon=True).start()
        except Exception:
            self.stop()
            raise

    def healthy(self):
        return bool(self.running and self.sockets)

    def stop(self):
        self.running = False
        for sock in self.sockets:
            try:
                sock.close()
            except OSError:
                pass
        self.sockets.clear()
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = None


class DnsSynchronizer:
    """Sync VPN DNS into systemd-resolved and self-heal if systemd-resolved restarts."""

    def __init__(self, interface):
        self.interface = interface
        self.previous_key = None
        self.resolved_pid = None
        self.last_pid_check = 0
        self.last_health_check = None
        self.last_restart = None

    @staticmethod
    def _current_resolved_pid():
        result = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', 'systemd-resolved'],
                                capture_output=True, text=True, timeout=5)
        return result.stdout.strip() if result.returncode == 0 else None

    @staticmethod
    def _resolved_stub_wedged(tcp_path='/proc/net/tcp', threshold=1024):
        try:
            for line in pathlib.Path(tcp_path).read_text().splitlines():
                parts = line.split()
                if len(parts) > 4 and parts[1] == '3500007F:0035' and parts[3] == '0A':
                    _, rx_q = (int(x, 16) for x in parts[4].split(':'))
                    if rx_q >= threshold:
                        return True
        except (OSError, ValueError):
            pass
        return False

    def poll(self, policy):
        now = time.monotonic()
        exists = pathlib.Path('/sys/class/net', self.interface).exists()
        dns = corporate_dns(policy.get('prefixes', []), policy.get('dns', []))
        active = bool(policy.get('up') and exists and dns)
        key = json.dumps([active, dns, policy.get('domains')], sort_keys=True)
        pid_changed = False
        restarted = False
        if self.last_health_check is None or now - self.last_health_check >= 15:
            self.last_health_check = now
            if ((self.last_restart is None or now - self.last_restart >= 60)
                    and self._resolved_stub_wedged()):
                print('systemd-resolved TCP stub backlog saturated; restarting systemd-resolved', flush=True)
                run(['systemctl', 'restart', 'systemd-resolved'], check=False)
                self.last_restart = now
                self.resolved_pid = None
                restarted = True
        if active and now - self.last_pid_check >= 15:
            self.last_pid_check = now
            current_pid = self._current_resolved_pid()
            if current_pid and current_pid != '0' and current_pid != self.resolved_pid:
                pid_changed = self.resolved_pid is not None
                self.resolved_pid = current_pid
        if key != self.previous_key or pid_changed or restarted:
            try:
                if active:
                    run(['resolvectl', 'dns', self.interface] + dns)
                    domains = ['~' + d.lstrip('*.') for d in policy.get('domains', [])] or ['~.']
                    run(['resolvectl', 'domain', self.interface] + domains)
                    run(['resolvectl', 'default-route', self.interface, 'no'])
                    self.resolved_pid = self._current_resolved_pid()
                    self.last_pid_check = now
                elif exists:
                    run(['resolvectl', 'revert', self.interface], check=False)
                run(['resolvectl', 'flush-caches'], check=False)
                save_json(_config.RUN / 'dns-status.json', {
                    'vpn_dns_active': active, 'error': None,
                    'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                })
                self.previous_key = key
            except Exception as error:
                save_json(_config.RUN / 'dns-status.json', {
                    'vpn_dns_active': False, 'error': type(error).__name__,
                    'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                })

    def revert(self):
        if pathlib.Path('/sys/class/net', self.interface).exists():
            run(['resolvectl', 'revert', self.interface], check=False)
        run(['resolvectl', 'flush-caches'], check=False)
        save_json(_config.RUN / 'dns-status.json', {
            'vpn_dns_active': False, 'error': None,
            'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        })


class TailscaleFollower:
    """Background follower: publish VPN prefixes when exit-node advertisement is active."""

    def __init__(self):
        self.previous = None
        self.attempts = 0
        self.retry_at = 0

    @staticmethod
    def preferences():
        result = subprocess.run(['tailscale', 'debug', 'prefs'],
                                capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise RuntimeError('Cannot read Tailscale preferences')
        return json.loads(result.stdout)

    def step(self):
        try:
            prefs = self.preferences()
            routes = desired_routes(read_policy(), prefs)
            key = tuple(routes)
            if key != self.previous:
                self.previous, self.attempts, self.retry_at = key, 0, 0
            current = [v for v in (prefs.get('AdvertiseRoutes') or [])
                       if v not in ('0.0.0.0/0', '::/0')]
            if set(current) != set(routes) and self.attempts < 4 and time.monotonic() >= self.retry_at:
                self.attempts += 1
                self.retry_at = time.monotonic() + min(15 * 2 ** (self.attempts - 1), 60)
                result = subprocess.run(['tailscale', 'set', '--advertise-routes=' + ','.join(routes)],
                                        capture_output=True, timeout=15)
                if result.returncode:
                    raise RuntimeError(f'Tailscale route publication failed (exit {result.returncode})')
                current = routes
                print(f'Tailscale destinations updated: {len(routes)} prefixes', flush=True)
            ready = set(current) == set(routes)
            save_json(_config.RUN / 'tailscale-policy-status.json', {
                'state': 'ready' if ready else ('exhausted' if self.attempts == 4 else 'retrying'),
                'exit_advertised': '0.0.0.0/0' in (prefs.get('AdvertiseRoutes') or []),
                'prefix_count': len(routes), 'attempts': self.attempts,
                'error': None if ready else 'Routes differ',
                'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            })
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            print(f'Tailscale policy sync failed: {type(error).__name__}; '
                  f'attempts {self.attempts}/4', flush=True)
            save_json(_config.RUN / 'tailscale-policy-status.json', {
                'state': 'exhausted' if self.attempts == 4 else 'retrying',
                'error': 'Tailscale policy sync failed',
                'attempts': self.attempts,
                'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            })

    def serve(self, stop_event):
        while not stop_event.is_set():
            self.step()
            stop_event.wait(3.0)


def port_listening(port):
    for filename in ('/proc/net/tcp', '/proc/net/tcp6'):
        path = pathlib.Path(filename)
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) > 3 and fields[3] == '0A' and int(fields[1].split(':')[1], 16) == port:
                return True
    return False


def rotate_logs(logs_dir):
    for path in logs_dir.glob('*.log'):
        if path.stat().st_size > 5 * 1024 * 1024:
            with path.open('rb') as stream:
                stream.seek(-1024 * 1024, 2)
                tail = stream.read()
            path.with_suffix('.log.1').write_bytes(tail)
            with path.open('r+b') as stream:
                stream.truncate(0)


def apply_base_entry():
    config = _config.load_config()
    proxy_off()
    apply_base(config, read_policy())
    configure_udp_gro(config)
    configure_resolved(config)


def stop_post_entry():
    proxy_off()
    try:
        config = _config.load_config()
    except Exception:
        return
    DnsSynchronizer(config['vpn']['interface']).revert()
    policy = read_policy()
    if policy.get('up'):
        policy['up'] = False
        save_json(_config.DATA / 'vpn-policy.json', policy)
    apply_base(config, policy)


def run_daemon():
    _config.DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    _config.RUN.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs = _config.DATA / 'logs'
    logs.mkdir(exist_ok=True, mode=0o700)
    config = _config.load_config()
    stop_event = threading.Event()

    def stop_signal(*_):
        stop_event.set()

    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)

    policy = read_policy()
    policy['up'] = False
    save_json(_config.DATA / 'vpn-policy.json', policy)
    proxy_off()
    apply_base(config, policy)
    configure_udp_gro(config)

    dns_sync = DnsSynchronizer(config['vpn']['interface'])
    dns_filter = None
    components = []
    if config['clash'].get('enabled', True):
        dns_filter = Ipv4DnsFilter(('127.0.0.1', resolve_lan_address(config)))
        dns_filter.start()
        mihomo = _config.render_mihomo(config)
        runtime = _config.DATA / 'mihomo'
        runtime.mkdir(exist_ok=True, mode=0o700)
        runtime_config = runtime / 'generated.yaml'
        runtime_config.write_text(yaml.safe_dump(mihomo, allow_unicode=True, sort_keys=False))
        os.chmod(runtime_config, 0o600)
        mihomo_bin = str(_config.PROJECT / 'bin/mihomo')
        if not pathlib.Path(mihomo_bin).is_file():
            mihomo_bin = 'mihomo'
        mihomo_env = _config.mihomo_env()
        run([mihomo_bin, '-t', '-d', str(runtime), '-f', str(runtime_config)], env=mihomo_env)
        components.append(Component(
            'clash', [mihomo_bin, '-d', str(runtime), '-f', str(runtime_config)],
            config['clash'].get('attempts', 3), env=mihomo_env,
        ))
    if config['vpn'].get('enabled', True):
        vpn = config['vpn']
        vpn_command, password_file = _config.openconnect_command(vpn, _config.CONFIG.parent)
        components.append(Component(
            'vpn', vpn_command, vpn.get('attempts', 4), password_file,
            retry_delay=vpn.get('retry_delay_seconds', 15),
            retry_max_delay=vpn.get('retry_max_delay_seconds', 60),
            stable_reset_seconds=vpn.get('stable_reset_seconds', 600),
            preconnect=lambda server=vpn['server']: tcp_reachable(server),
        ))
    if config['clash'].get('enabled', True) and config.get('usage', {}).get('enabled', True):
        components.append(Component(
            'usage', [sys.executable, str(pathlib.Path(__file__).with_name('usage.py')), '--collect'], 3,
        ))

    if config['network'].get('tailscale_exit', False):
        follower = TailscaleFollower()
        threading.Thread(target=follower.serve, args=(stop_event,), daemon=True).start()

    last_network_state = None
    last_routing_check = 0
    last_rotate = 0
    try:
        while not stop_event.is_set():
            for comp in components:
                for directory in (_config.RUN, _config.DATA):
                    stop_file = directory / ('stop-' + comp.name)
                    if stop_file.exists():
                        stop_file.unlink(missing_ok=True)
                        comp.disable()
                    retry_file = directory / ('retry-' + comp.name)
                    if retry_file.exists():
                        retry_file.unlink(missing_ok=True)
                        comp.retry()
                comp.poll(healthy=comp.name == 'vpn' and read_policy().get('up', False))
            policy = read_policy()
            dns_sync.poll(policy)
            clash = next((c for c in components if c.name == 'clash'), None)
            capture = bool(clash and clash.process and port_listening(7893)
                           and (dns_filter is None or dns_filter.healthy()))
            network_state = json.dumps([capture, policy], sort_keys=True)
            if network_state != last_network_state:
                apply_base(config, policy)
                configure_udp_gro(config)
                if capture:
                    proxy_on(config, policy)
                else:
                    proxy_off()
                last_network_state = network_state
                last_routing_check = time.monotonic()
                print(f'Network updated: proxy={capture}, VPN={policy.get("up", False)}', flush=True)
            elif capture and time.monotonic() - last_routing_check >= 5:
                if ensure_proxy_routing():
                    print('Transparent proxy routing restored after external changes', flush=True)
                last_routing_check = time.monotonic()
            save_json(_config.RUN / 'status.json', {
                'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                'transparent_proxy': capture,
                'vpn_connected': policy.get('up', False),
                'vpn_prefix_count': len(policy.get('prefixes', [])),
                'vpn_dns_count': len(policy.get('dns', [])),
                'components': {c.name: c.status() for c in components},
            })
            if time.monotonic() - last_rotate > 30:
                rotate_logs(logs)
                last_rotate = time.monotonic()
            stop_event.wait(1.0)
    finally:
        stop_event.set()
        for comp in components:
            if comp.name == 'usage':
                comp.stop()
        proxy_off()
        if dns_filter is not None:
            dns_filter.stop()
        for comp in components:
            if comp.name != 'usage':
                comp.stop()
        dns_sync.revert()
        policy = read_policy()
        policy['up'] = False
        save_json(_config.DATA / 'vpn-policy.json', policy)
        apply_base(config, policy)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--apply-base', action='store_true')
    group.add_argument('--stop-post', action='store_true')
    args = parser.parse_args(argv)
    if args.apply_base:
        apply_base_entry()
    elif args.stop_post:
        stop_post_entry()
    else:
        run_daemon()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
