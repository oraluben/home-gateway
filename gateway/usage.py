"""Sampled Mihomo traffic ledger (low-wear WAL) and independent 1Hz collector."""
import argparse
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import datetime
import fcntl
import http.client
import json
import os
import pathlib
import re
import shutil
import signal
import sqlite3
import time
import uuid

try:
    from . import config as _config
except ImportError:
    import config as _config

FLUSH_INTERVAL_SECONDS = 15

SCHEMA = """
CREATE TABLE attribution (
 id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE,
 source TEXT NOT NULL, protocol TEXT NOT NULL, host TEXT NOT NULL,
 destination TEXT NOT NULL, port INTEGER NOT NULL, inbound TEXT NOT NULL,
 outbound TEXT NOT NULL, kind TEXT NOT NULL, chain TEXT NOT NULL,
 rule TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE samples (
 id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, core TEXT NOT NULL,
 time_ms INTEGER NOT NULL, start_ms INTEGER NOT NULL, mono_ns INTEGER NOT NULL,
 upload_total INTEGER NOT NULL, download_total INTEGER NOT NULL,
 upload INTEGER, download INTEGER, flags TEXT NOT NULL
);
CREATE INDEX samples_time ON samples(time_ms);
CREATE TABLE usage (
 sample_id INTEGER NOT NULL REFERENCES samples(id) ON DELETE CASCADE,
 attribution_id INTEGER NOT NULL REFERENCES attribution(id),
 start_ms INTEGER NOT NULL, quality TEXT NOT NULL,
 upload INTEGER NOT NULL CHECK(upload>=0), download INTEGER NOT NULL CHECK(download>=0),
 PRIMARY KEY(sample_id, attribution_id, start_ms, quality)
) WITHOUT ROWID;
CREATE INDEX usage_attribution ON usage(attribution_id);
CREATE TABLE checkpoints (
 key TEXT PRIMARY KEY, upload INTEGER NOT NULL, download INTEGER NOT NULL,
 seen_ms INTEGER NOT NULL, mono_ns INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX checkpoints_seen ON checkpoints(seen_ms);
PRAGMA user_version=1;
"""
GROUPS = {'host': "COALESCE(NULLIF(a.host,''),NULLIF(a.destination,''),'unknown')",
          'outbound': "COALESCE(NULLIF(a.outbound,''),'unknown')",
          'protocol': 'a.protocol', 'source': "COALESCE(NULLIF(a.source,''),'unknown')"}


def integer(value):
    if type(value) is not int or not 0 <= value < 2 ** 63:
        raise ValueError('Invalid traffic counter')
    return value


def text(value, limit=1024):
    return value[:limit] if isinstance(value, str) else ''


def started_ms(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('Invalid connection start')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Connection start has no timezone')
    return int(result.timestamp() * 1000)


def attribution(connection):
    metadata = connection.get('metadata') or {}
    if not isinstance(metadata, dict):
        raise ValueError('Invalid metadata')
    chain = connection.get('chains') or []
    if not isinstance(chain, list) or len(chain) > 64 or not all(isinstance(v, str) for v in chain):
        raise ValueError('Invalid proxy chain')
    chain = [text(v) for v in chain]
    outbound = chain[0] if chain else ''
    kind = ('direct' if outbound == 'DIRECT' else 'unknown'
            if not outbound or outbound in ('REJECT', 'REJECT-DROP', 'PASS') else 'proxy')
    protocol = metadata.get('network')
    protocol = protocol if protocol in ('tcp', 'udp') else 'unknown'
    try:
        port = int(metadata.get('destinationPort') or 0)
    except (ValueError, TypeError):
        port = 0
    return (text(metadata.get('sourceIP')), protocol, text(metadata.get('host')).lower().rstrip('.'),
            text(metadata.get('destinationIP')), port if 0 <= port <= 65535 else 0,
            text(metadata.get('type')), outbound, kind,
            json.dumps(chain, ensure_ascii=False, separators=(',', ':')),
            text(connection.get('rule')), text(connection.get('rulePayload'), 4096))


@dataclass
class Checkpoint:
    upload: int
    download: int
    seen_ms: int
    mono_ns: int


class Ledger:
    """Only flush writes. Usage rows and corresponding high-water marks commit together."""

    def __init__(self, path, *, max_bytes=1024 ** 3):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=0.5, isolation_level=None)
        os.chmod(self.path, 0o600)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('PRAGMA cache_size=-4096')
        self.db.execute('PRAGMA journal_size_limit=8388608')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            if self.db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]:
                raise ValueError('Unrecognized usage database')
            self.db.executescript('BEGIN;\n' + SCHEMA + '\nCOMMIT;')
        elif version != 1:
            raise ValueError('Unsupported usage database version')
        page_size = self.db.execute('PRAGMA page_size').fetchone()[0]
        self.db.execute('PRAGMA max_page_count=' + str(max(128, max_bytes // page_size)))
        self.db.row_factory = sqlite3.Row
        row = self.db.execute('SELECT * FROM samples ORDER BY id DESC LIMIT 1').fetchone()
        self.previous = dict(row) if row else None
        self.next_id = (row['id'] if row else 0) + 1
        self.next_attr = self.db.execute('SELECT COALESCE(max(id),0)+1 FROM attribution').fetchone()[0]
        self.connections = {row['key']: Checkpoint(row['upload'], row['download'], row['seen_ms'], row['mono_ns'])
                            for row in self.db.execute('SELECT * FROM checkpoints ORDER BY seen_ms DESC LIMIT 50000')}
        self.cache = OrderedDict()
        self.attributes, self.samples, self.rows, self.dirty = {}, [], [], {}
        self.reset_checkpoints = False
        self.run_id, self.sequence = uuid.uuid4().hex, 0
        self.last_commit_ms = row['time_ms'] if row else None
        self.failed = False

    def close(self):
        self.db.close()

    def dimension(self, values):
        key = json.dumps(values, ensure_ascii=False, separators=(',', ':'))
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if key in self.attributes:
            return self.attributes[key][0]
        row = self.db.execute('SELECT id FROM attribution WHERE key=?', (key,)).fetchone()
        if row:
            result = row[0]
        else:
            result, self.next_attr = self.next_attr, self.next_attr + 1
            self.attributes[key] = (result, key, *values)
        self.cache[key] = result
        if len(self.cache) > 4096:
            self.cache.popitem(last=False)
        return result

    def ingest(self, snapshot, core, wall_ms, mono_ns):
        upload, download = integer(snapshot.get('uploadTotal')), integer(snapshot.get('downloadTotal'))
        items = snapshot.get('connections')
        if items is None:
            items = []
        if not isinstance(items, list) or len(items) > 20000:
            raise ValueError('Invalid connection list')
        previous = self.previous
        initial, changed = previous is None, previous is not None and previous['core'] != core
        flags = set()
        start = previous['time_ms'] if previous else wall_ms
        elapsed = (mono_ns - previous['mono_ns']) / 1e6 if previous and not changed else None
        gap = bool(previous and (changed or elapsed < 0 or elapsed > 1800))
        if initial:
            flags.add('baseline')
            global_up = global_down = None
        elif changed:
            flags.add('core_changed')
            self.connections.clear()
            self.dirty.clear()
            self.reset_checkpoints = True
            global_up, global_down = upload, download
        else:
            global_up = upload - previous['upload_total'] if upload >= previous['upload_total'] else None
            global_down = download - previous['download_total'] if download >= previous['download_total'] else None
            if global_up is None or global_down is None:
                flags.add('global_reset')
        clock_jump = bool(previous and (wall_ms < start or
                          (elapsed is not None and abs((wall_ms - start) - elapsed) > 2000)))
        if clock_jump:
            flags.add('clock_jump')
        if gap:
            flags.add('gap')
        merged, unique = defaultdict(lambda: [0, 0]), {}
        for item in items:
            try:
                if not isinstance(item, dict):
                    raise ValueError('Invalid connection')
                metadata = item.get('metadata') or {}
                if not isinstance(metadata, dict):
                    raise ValueError('Invalid metadata')
                if text(metadata.get('type')).lower() == 'inner':
                    continue
                identifier, stamp = item.get('id'), item.get('start')
                if not isinstance(identifier, str) or not identifier or len(identifier) > 128:
                    raise ValueError('Invalid connection ID')
                born = started_ms(stamp)
                up, down = integer(item.get('upload')), integer(item.get('download'))
                key = json.dumps((core, identifier, stamp), separators=(',', ':'))
                values = attribution(item)
                if key in unique:
                    flags.add('duplicate_connection')
                    old = unique[key]
                    if old[3] != values:
                        raise ValueError('Conflicting connection metadata')
                    up, down = max(up, old[0]), max(down, old[1])
                unique[key] = (up, down, born, values)
            except (ValueError, TypeError, OverflowError):
                flags.add('invalid_connection')
        for key, (up, down, born, values) in unique.items():
            old = self.connections.get(key)
            if old:
                du, dd = max(0, up - old.upload), max(0, down - old.download)
                if up < old.upload or down < old.download:
                    flags.add('connection_regression')
                since = old.seen_ms
                recovered = gap or clock_jump or mono_ns - old.mono_ns > 1800 * 1000000
                high_up, high_down = max(up, old.upload), max(down, old.download)
            else:
                count = not initial and (changed or (not clock_jump and born >= start))
                du, dd = (up, down) if count else (0, 0)
                since, recovered = (start if count else wall_ms), gap or clock_jump
                high_up, high_down = up, down
                if not initial and not changed and not count:
                    flags.add('late_connection_baseline')
            checkpoint = Checkpoint(high_up, high_down, wall_ms, mono_ns)
            self.connections[key] = self.dirty[key] = checkpoint
            if du or dd:
                dimension = self.dimension(values)
                target = merged[(dimension, since, 'recovered' if recovered else 'normal')]
                target[0] += du
                target[1] += dd
        self.sequence += 1
        sample = dict(id=self.next_id, token=f'{self.run_id}:{self.sequence}', core=core,
                      time_ms=wall_ms, start_ms=start, mono_ns=mono_ns, upload_total=upload,
                      download_total=download, upload=global_up, download=global_down,
                      flags=json.dumps(sorted(flags)))
        self.next_id += 1
        self.samples.append(sample)
        self.rows.extend((sample['id'], dimension, since, quality, up, down)
                         for (dimension, since, quality), (up, down) in merged.items())
        self.previous = sample
        if len(self.connections) > 50000:
            active = set(unique)
            recent = sorted((key for key in self.connections if key not in active),
                            key=lambda key: self.connections[key].seen_ms, reverse=True)
            keep = active | set(recent[:max(0, 40000 - len(active))])
            self.connections = {key: value for key, value in self.connections.items() if key in keep}
        return sorted(flags)

    def flush(self):
        if self.failed:
            raise RuntimeError('Ledger must reopen after a failed transaction')
        if not self.samples:
            return
        try:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.executemany('INSERT INTO attribution VALUES (' + ','.join('?' * 13) + ')',
                                self.attributes.values())
            fields = ('id', 'token', 'core', 'time_ms', 'start_ms', 'mono_ns', 'upload_total',
                      'download_total', 'upload', 'download', 'flags')
            self.db.executemany('INSERT INTO samples VALUES (' + ','.join('?' * len(fields)) + ')',
                                [tuple(sample[name] for name in fields) for sample in self.samples])
            self.db.executemany('INSERT INTO usage VALUES (?,?,?,?,?,?)', self.rows)
            if self.reset_checkpoints:
                self.db.execute('DELETE FROM checkpoints')
            self.db.executemany('INSERT INTO checkpoints VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET '
                                'upload=excluded.upload,download=excluded.download,'
                                'seen_ms=excluded.seen_ms,mono_ns=excluded.mono_ns',
                                [(key, value.upload, value.download, value.seen_ms, value.mono_ns)
                                 for key, value in self.dirty.items()])
            self.db.execute('COMMIT')
        except Exception:
            self.failed = True
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise
        self.last_commit_ms = self.samples[-1]['time_ms']
        self.attributes.clear()
        self.samples.clear()
        self.rows.clear()
        self.dirty.clear()
        self.reset_checkpoints = False

    def prune(self, now_ms, retention_hours=48):
        if self.samples:
            raise RuntimeError('Flush before retention maintenance')
        cutoff = now_ms - retention_hours * 3600000
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('DELETE FROM samples WHERE id IN (SELECT id FROM samples WHERE time_ms<? '
                            'AND id<>(SELECT max(id) FROM samples) ORDER BY id LIMIT 1000)', (cutoff,))
            self.db.execute('DELETE FROM checkpoints WHERE seen_ms<?', (now_ms - 3600000,))
            self.db.execute('DELETE FROM checkpoints WHERE key IN (SELECT key FROM checkpoints '
                            'ORDER BY seen_ms DESC LIMIT -1 OFFSET 50000)')
            self.db.execute('DELETE FROM attribution WHERE id IN (SELECT a.id FROM attribution a '
                            'WHERE NOT EXISTS(SELECT 1 FROM usage u WHERE u.attribution_id=a.id) LIMIT 1000)')
        self.cache.clear()
        self.connections = {key: value for key, value in self.connections.items()
                            if value.seen_ms >= now_ms - 3600000}


def duration(value):
    match = re.fullmatch(r'([1-9][0-9]*)([smhd])', value)
    if not match:
        raise ValueError('Use a duration such as 15m, 1h or 2d')
    seconds = int(match[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]]
    if seconds > 366 * 86400:
        raise ValueError('Query duration exceeds 366 days')
    return seconds


def report(path, *, since='1h', group_by='host', proxy_only=False, limit=20, bucket_seconds=60, now_ms=None):
    if group_by not in (*GROUPS, 'time') or not 1 <= limit <= 500 or bucket_seconds not in (1, 60, 3600):
        raise ValueError('Invalid usage query')
    end = int(time.time() * 1000) if now_ms is None else now_ms
    cutoff = end - duration(since) * 1000
    uri = pathlib.Path(path).resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True, timeout=0.5)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        totals = dict(db.execute(
            'SELECT count(*) AS samples,min(time_ms) AS first_sample_ms,'
            'max(time_ms) AS last_sample_ms,COALESCE(sum(upload),0) AS upload,'
            'COALESCE(sum(download),0) AS download,'
            'sum(CASE WHEN upload IS NULL OR download IS NULL THEN 1 ELSE 0 END) AS unknown_intervals,'
            'sum(CASE WHEN flags<>\'[]\' THEN 1 ELSE 0 END) AS flagged_samples '
            'FROM samples WHERE time_ms>? AND time_ms<=? AND start_ms>=?',
            (cutoff, end, cutoff),
        ).fetchone())
        filters = 's.time_ms>? AND s.time_ms<=?' + (" AND a.kind='proxy'" if proxy_only else '')
        base = (' FROM usage u JOIN samples s ON s.id=u.sample_id '
                'JOIN attribution a ON a.id=u.attribution_id WHERE ' + filters)
        observed = dict(db.execute(
            'SELECT COALESCE(sum(CASE WHEN u.start_ms>=? THEN u.upload ELSE 0 END),0) AS upload,'
            'COALESCE(sum(CASE WHEN u.start_ms>=? THEN u.download ELSE 0 END),0) AS download,'
            "COALESCE(sum(CASE WHEN u.start_ms>=? AND u.quality='recovered' THEN u.upload ELSE 0 END),0) AS recovered_upload,"
            "COALESCE(sum(CASE WHEN u.start_ms>=? AND u.quality='recovered' THEN u.download ELSE 0 END),0) AS recovered_download,"
            'COALESCE(sum(CASE WHEN u.start_ms<? THEN u.upload+u.download ELSE 0 END),0) AS boundary_bytes'
            + base, (cutoff,) * 5 + (cutoff, end),
        ).fetchone())
        expression = (f'(s.time_ms/{bucket_seconds * 1000})*{bucket_seconds * 1000}'
                      if group_by == 'time' else GROUPS[group_by])
        selected = base + ' AND u.start_ms>=?' + (" AND u.quality='normal'" if group_by == 'time' else '')
        order = 'label DESC' if group_by == 'time' else '(sum(u.upload)+sum(u.download)) DESC,label'
        groups = [dict(row) for row in db.execute(
            'SELECT ' + expression + ' AS label,sum(u.upload) AS upload,'
            'sum(u.download) AS download,'
            "sum(CASE WHEN u.quality='recovered' THEN u.upload+u.download ELSE 0 END) AS recovered_bytes"
            + selected + ' GROUP BY label ORDER BY ' + order + ' LIMIT ?',
            (cutoff, end, cutoff, limit),
        )]
        return {'since': since, 'group_by': group_by, 'proxy_only': proxy_only, 'global': totals,
                'observed': observed, 'groups': groups,
                'difference': None if proxy_only else {'upload': totals['upload'] - observed['upload'],
                                                       'download': totals['download'] - observed['download']},
                'notes': ['Global includes DIRECT; never add global and observed.',
                          'Short-lived connections and closing tails may lack attribution.',
                          'Boundary-overlapping bytes are excluded and reported separately.',
                          'Time groups exclude recovered intervals; see recovered totals.']}
    finally:
        db.close()


def format_bytes(value):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if abs(value) < 1024 or unit == 'TiB':
            return f'{value:.1f} {unit}'
        value /= 1024


def print_report(value):
    global_, observed = value['global'], value['observed']
    print(f"Window: {value['since']}; committed samples: {global_['samples']}; group: {value['group_by']}")
    print(f"Last sample (UTC Unix ms): {global_['last_sample_ms']}; "
          f"unknown intervals: {global_['unknown_intervals'] or 0}; flagged samples: {global_['flagged_samples'] or 0}")
    print('Mihomo global (including DIRECT): upload ' + format_bytes(global_['upload'])
          + '; download ' + format_bytes(global_['download']))
    print(('Observed proxy' if value['proxy_only'] else 'Observed attributed') + ': upload '
          + format_bytes(observed['upload']) + '; download ' + format_bytes(observed['download']))
    if value['difference']:
        print('Global minus observed: upload ' + format_bytes(value['difference']['upload'])
              + '; download ' + format_bytes(value['difference']['download']) + ' (not extra traffic)')
    print('UPLOAD         DOWNLOAD       DESTINATION / GROUP')
    for row in value['groups']:
        label = (datetime.fromtimestamp(row['label'] / 1000).astimezone().isoformat()
                 if value['group_by'] == 'time' else row['label'])
        print(f"{format_bytes(row['upload']):<14} {format_bytes(row['download']):<14} {label}")
    print('Recovered interval bytes: ' + format_bytes(observed['recovered_upload'] + observed['recovered_download'])
          + '; excluded boundary bytes: ' + format_bytes(observed['boundary_bytes']))
    print('Sampled attribution can miss short connections/tails; global and detail are separate views.')


class ControllerError(OSError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def error_name(error):
    code = getattr(error, 'sqlite_errorname', None) or getattr(error, 'code', None)
    return type(error).__name__ + (':' + code if code else '')


def core_identity():
    status_path = _config.RUN / 'status.json'
    if not status_path.exists():
        status_path = _config.DATA / 'status.json'
    status = json.loads(status_path.read_text())
    pid = status.get('components', {}).get('clash', {}).get('pid')
    if type(pid) is not int or pid <= 0:
        raise OSError('Mihomo is not running')
    if pathlib.Path(f'/proc/{pid}/exe').resolve().name != 'mihomo':
        raise OSError('Mihomo process identity is stale')
    stat = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    if stat[0] == 'Z':
        raise OSError('Mihomo has exited')
    boot = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return f'{boot}:{pid}:{stat[19]}'


class Controller:
    def __init__(self, config):
        address, self.port = _config.controller_listener(config)
        self.host = _config.controller_connect_host(address)
        self.secret = config['mihomo'].get('secret', '')
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def snapshot(self):
        if self.connection is None:
            self.connection = http.client.HTTPConnection(self.host, self.port, timeout=1.5)
        try:
            headers = {'Authorization': 'Bearer ' + self.secret} if self.secret else {}
            self.connection.request('GET', '/connections', headers=headers)
            response = self.connection.getresponse()
            if response.status != 200:
                raise ControllerError(f'HTTP_{response.status}', f'Controller HTTP {response.status}')
            deadline = time.monotonic() + 1.5
            chunks, length = [], 0
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                length += len(chunk)
                if length > 8 * 1024 * 1024 or time.monotonic() > deadline:
                    raise ControllerError('response_limit', 'Controller response limit exceeded')
            result = json.loads(b''.join(chunks))
            if not isinstance(result, dict):
                raise ValueError('Invalid controller response')
            return result
        except Exception:
            self.close()
            raise


def collect():
    os.umask(0o077)
    _config.DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    _config.RUN.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (_config.DATA / 'usage.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = _config.load_config()
    options = config.get('usage', {})
    retention = options.get('retention_hours', 48)
    budget = options.get('max_mib', 1024)
    if (type(retention) is not int or not 1 <= retention <= 8760
            or type(budget) is not int or not 16 <= budget <= 16384):
        raise ValueError('Invalid usage retention or storage budget')
    if shutil.disk_usage(_config.DATA).free < 64 * 1024 * 1024:
        raise OSError('Insufficient space for usage accounting')
    ledger = Ledger(_config.DATA / 'usage.sqlite3', max_bytes=budget * 1024 * 1024)
    controller = Controller(config)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    state = {'state': 'starting', 'pid': os.getpid(), 'last_success_ms': None,
             'last_commit_ms': ledger.last_commit_ms, 'errors': 0, 'sample_ms': None,
             'retention_hours': retention, 'max_mib': budget, 'flags': []}

    def publish():
        state['updated_ms'] = int(time.time() * 1000)
        state['last_commit_ms'] = ledger.last_commit_ms
        _config.save_json(_config.RUN / 'usage-status.json', state)

    tick = commit = maintenance = time.monotonic()
    failures, last_publish = 0, 0
    try:
        publish()
        while not stopping:
            began = time.monotonic()
            try:
                before = core_identity()
                snapshot = controller.snapshot()
                if before != core_identity():
                    raise OSError('Mihomo changed during sampling')
                wall, mono = int(time.time() * 1000), time.monotonic_ns()
                flags = ledger.ingest(snapshot, before, wall, mono)
                state.update(state='running', last_success_ms=wall, flags=flags,
                             sample_ms=round((time.monotonic() - began) * 1000, 2), error=None)
                failures = 0
            except (OSError, ValueError, http.client.HTTPException) as error:
                state.update(state='degraded', error=error_name(error), errors=state['errors'] + 1)
                failures = min(failures + 1, 5)
                controller.close()
            now = time.monotonic()
            if now - commit >= FLUSH_INTERVAL_SECONDS:
                ledger.flush()
                commit = now
            if now - maintenance >= 60:
                ledger.flush()
                ledger.prune(int(time.time() * 1000), retention)
                maintenance = now
                if shutil.disk_usage(_config.DATA).free < 64 * 1024 * 1024:
                    raise OSError('Insufficient space for usage accounting')
            if now - last_publish >= 5:
                publish()
                last_publish = now
            interval = min(30, 2 ** failures) if failures else 1
            tick += interval
            if tick < now:
                tick = now + interval
            while not stopping and time.monotonic() < tick:
                time.sleep(min(0.2, max(0, tick - time.monotonic())))
        ledger.flush()
        state['state'] = 'stopped'
        publish()
    except Exception as error:
        state.update(state='error', error=error_name(error))
        try:
            publish()
        except OSError:
            pass
        raise
    finally:
        controller.close()
        ledger.close()
        lock.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--collect', action='store_true')
    args = parser.parse_args(argv)
    if args.collect:
        collect()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print('Usage collector stopped: ' + error_name(error), flush=True)
        raise SystemExit(1)
