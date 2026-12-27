"""Subscription refresh, offline candidate validation, hot-reload, and node fallback."""
import datetime
import fcntl
import hashlib
import http.client
import json
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import yaml

try:
    from . import config as _config
except ImportError:
    import config as _config

PHASE = 'starting'


def write(path, content):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + '.update.tmp')
    temporary.write_bytes(content)
    temporary.chmod(0o600)
    temporary.replace(path)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        infos = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)
        if not infos:
            raise OSError('No IPv4 address available for subscription host')
        last_error = None
        for family, socktype, proto, _, sockaddr in infos:
            sock = socket.socket(family, socktype, proto)
            try:
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                sock.close()
                last_error = exc
        raise last_error


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


def download(source, bootstrap_proxy=None):
    errors = []
    if urllib.parse.urlsplit(source['url']).scheme != 'https':
        raise ValueError('The subscription URL must use HTTPS')
    attempts = []
    if bootstrap_proxy:
        attempts.append((bootstrap_proxy, False))
    attempts.extend(((None, True), (None, False), ('http://127.0.0.1:7897', False)))
    for proxy, ipv4_only in attempts:
        try:
            handlers = [urllib.request.ProxyHandler({'https': proxy, 'http': proxy} if proxy else {})]
            if ipv4_only and not proxy:
                handlers.append(_IPv4HTTPSHandler(context=ssl.create_default_context()))
            opener = urllib.request.build_opener(*handlers)
            request = urllib.request.Request(source['url'], headers={
                'User-Agent': source.get('user_agent', 'clash-verge')})
            with opener.open(request, timeout=15) as response:
                if urllib.parse.urlsplit(response.url).scheme != 'https':
                    raise ValueError('The subscription redirected to an unencrypted URL')
                body = response.read(5 * 1024 * 1024 + 1)
            if len(body) > 5 * 1024 * 1024:
                raise ValueError('The subscription exceeds the size limit')
            return body
        except Exception as error:
            errors.append('HTTP ' + str(error.code)
                          if isinstance(error, urllib.error.HTTPError) else type(error).__name__)
    raise RuntimeError('Subscription download failed: ' + ', '.join(errors))


def api(config, path, method='GET', payload=None):
    address, port = _config.controller_listener(config)
    connect_host = _config.controller_connect_host(address)
    endpoint = f'http://{connect_host}:{port}'
    headers = {'Content-Type': 'application/json'}
    if config['mihomo'].get('secret'):
        headers['Authorization'] = 'Bearer ' + config['mihomo']['secret']
    request = urllib.request.Request(
        endpoint + path, headers=headers, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=8) as response:
        body = response.read()
        return json.loads(body) if body else None


def selections(config):
    return {name: item['now'] for name, item in api(config, '/proxies')['proxies'].items()
            if item.get('type', '').lower() == 'selector' and item.get('now')}


def restore_selections(config, previous):
    proxies = api(config, '/proxies')['proxies']
    patterns = config['subscription'].get('fallback_filters', {})
    selected = {}
    for name, item in proxies.items():
        if item.get('type', '').lower() != 'selector':
            continue
        options = item.get('all', [])
        choice = previous.get(name)
        if choice not in options:
            pattern = patterns.get(name)
            choice = (next((option for option in options if re.search(pattern, option, re.I)), None)
                      if pattern else None)
            if pattern and choice is None:
                raise ValueError('The updated subscription has no suitable node for a required group')
        if choice:
            api(config, '/proxies/' + urllib.parse.quote(name, safe=''), 'PUT', {'name': choice})
            selected[name] = choice
    return selected


def refresh(config, bootstrap_proxy=None):
    global PHASE
    PHASE = 'read-live-config'
    directory = _config.DATA / 'subscription'
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    cache = directory / 'current.yaml'
    runtime = _config.DATA / 'mihomo/generated.yaml'
    original_cache = cache.read_bytes() if cache.is_file() else None
    original_runtime = runtime.read_bytes()
    mode = api(config, '/configs').get('mode', 'rule')
    PHASE = 'download'
    body = download(config['subscription'], bootstrap_proxy=bootstrap_proxy)
    PHASE = 'validate'
    subscription = yaml.safe_load(body)
    generated = _config.render_mihomo(config, subscription)
    generated['mode'] = mode
    candidate = _config.DATA / 'mihomo/validate-subscription.yaml'
    write(candidate, yaml.safe_dump(generated, allow_unicode=True, sort_keys=False).encode())
    bundled = _config.PROJECT / 'bin/mihomo'
    mihomo = str(bundled) if bundled.is_file() else (shutil.which('mihomo') or '/usr/local/bin/mihomo')
    try:
        validation = subprocess.run([mihomo, '-t', '-d', str(_config.DATA / 'mihomo'), '-f', str(candidate)],
                                    capture_output=True, text=True, timeout=20, env=_config.mihomo_env())
        if validation.returncode:
            raise ValueError('Mihomo rejected the downloaded subscription')
    finally:
        candidate.unlink(missing_ok=True)
    previous = selections(config)
    changed = body != original_cache
    if changed:
        PHASE = 'apply'
        try:
            write(cache, body)
            write(runtime, yaml.safe_dump(generated, allow_unicode=True, sort_keys=False).encode())
            api(config, '/configs?force=true', 'PUT', {'path': str(runtime)})
            selected = restore_selections(config, previous)
            if original_cache:
                write(directory / 'previous.yaml', original_cache)
        except Exception:
            if original_cache is None:
                cache.unlink(missing_ok=True)
            else:
                write(cache, original_cache)
            write(runtime, original_runtime)
            try:
                api(config, '/configs?force=true', 'PUT', {'path': str(runtime)})
                restore_selections(config, previous)
            except Exception:
                raise RuntimeError('Subscription update failed and the old configuration could not be reloaded') from None
            raise RuntimeError('Subscription update failed; the previous configuration was restored') from None
    else:
        selected = previous
    return {'state': 'success', 'changed': changed, 'sha256': hashlib.sha256(body).hexdigest(),
            'nodes': len(subscription.get('proxies', [])),
            'groups': len(subscription.get('proxy-groups', [])),
            'rules': len(subscription.get('rules', [])), 'selected': selected}


def main():
    config = _config.load_config()
    if not config.get('subscription', {}).get('enabled', False):
        raise RuntimeError('Subscription updates are not enabled')
    directory = _config.DATA / 'subscription'
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = directory / 'update.lock'
    with lock.open('a') as stream:
        lock.chmod(0o600)
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status_path = _config.DATA / 'subscription-status.json'
        previous = json.loads(status_path.read_text()) if status_path.is_file() else {}
        now = datetime.datetime.now().astimezone().isoformat()
        try:
            status = refresh(config)
            status.update(last_attempt=now, last_success=now, error=None)
            write(status_path, (json.dumps(status, ensure_ascii=False, indent=2) + '\n').encode())
            print(json.dumps(status, ensure_ascii=False))
        except Exception as error:
            previous.update(state='failed', last_attempt=now, error=type(error).__name__, phase=PHASE,
                            using_last_good=(directory / 'current.yaml').is_file())
            if isinstance(error, urllib.error.HTTPError):
                previous['http_status'] = error.code
            if PHASE == 'download' and isinstance(error, RuntimeError):
                previous['download_error'] = str(error)
            write(status_path, (json.dumps(previous, ensure_ascii=False, indent=2) + '\n').encode())
            print(json.dumps(previous, ensure_ascii=False))
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
