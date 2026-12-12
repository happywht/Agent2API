#!/usr/bin/env python3
"""Offline acceptance checks for the relay integration on a candidate commit."""
import json
import contextlib
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
DASH = ROOT / 'scripts' / 'relay-dashboard'


def run(args, env=None):
    print('+', ' '.join(map(str, args)), flush=True)
    subprocess.run(args, cwd=ROOT, env=env, check=True)


def create_fixture(base):
    gw, agent, out, ops = (base / name for name in ('gateway', 'agent', 'out', 'ops'))
    for path in (gw, agent, out, ops):
        path.mkdir()
    (gw / 'logs').mkdir()
    now = int(time.time())
    with contextlib.closing(sqlite3.connect(gw / 'one-api.db')) as db:
        db.executescript('''
            CREATE TABLE channels(id INTEGER, name TEXT, priority INTEGER);
            CREATE TABLE abilities(model TEXT, priority INTEGER, enabled INTEGER);
            CREATE TABLE logs(created_at INTEGER, model_name TEXT, prompt_tokens INTEGER,
              completion_tokens INTEGER, quota INTEGER, other TEXT, is_stream INTEGER, type INTEGER);
            INSERT INTO channels VALUES (1, 'sample', 10);
            INSERT INTO abilities VALUES ('sample-model', 10, 1);
        ''')
        good = {'request_path': '/v1/chat/completions', 'frt': 2500,
                'cache_tokens': 60, 'admin_info': {'use_channel': [1, 2]},
                'stream_status': {'status': 'ok', 'end_reason': 'done'}}
        bad = {'request_path': '/v1/chat/completions', 'cache_tokens': 0,
               'stream_status': {'status': 'error', 'end_reason': 'client_gone'}}
        db.execute('INSERT INTO logs VALUES (?,?,?,?,?,?,?,?)',
                   (now - 10, 'sample-model', 100, 10, 3, json.dumps(good), 1, 2))
        db.execute('INSERT INTO logs VALUES (?,?,?,?,?,?,?,?)',
                   (now - 5, 'sample-model', 50, 0, 7, json.dumps(bad), 1, 2))
        db.commit()
    with contextlib.closing(sqlite3.connect(agent / 'agent2api.db')) as db:
        db.executescript('''
            CREATE TABLE accounts(id TEXT, provider TEXT, enabled INTEGER);
            CREATE TABLE account_usage_records(account_id TEXT, remaining REAL, unlimited INTEGER,
              code TEXT, last_success_at INTEGER, error TEXT);
            CREATE TABLE kv(key TEXT, value TEXT);
            INSERT INTO accounts VALUES('a','fixture',1);
        ''')
        db.execute('INSERT INTO account_usage_records VALUES(?,?,?,?,?,?)',
                   ('a', 42, 0, None, now * 1000, None))
        db.execute('INSERT INTO kv VALUES(?,?)', ('customProviders', json.dumps([{'id': 'fixture', 'name': 'Fixture'}])))
        db.commit()
    return gw, agent, out, ops


def check_dashboard():
    with tempfile.TemporaryDirectory(prefix='relay-ci-') as tmp:
        gw, agent, out, ops = create_fixture(Path(tmp))
        env = dict(os.environ, RELAY_GATEWAY_DATA=str(gw), RELAY_AGENT_DATA=str(agent),
                   RELAY_OUTPUT_DIR=str(out), RELAY_OPS_DIR=str(ops))
        run([sys.executable, '-B', str(DASH / 'snapshot.py')], env)
        for days in (1, 7, 14):
            payload = json.loads((out / f'{days}.json').read_text(encoding='utf-8'))
            assert payload['days'] == days
            summary = payload['summary']
            assert (summary['requests'], summary['ok'], summary['disconnect']) == (2, 1, 1)
            assert (summary['p50'], summary['p95'], summary['cache']) == (2.5, 2.5, 40.0)
            assert (summary['failover'], summary['charged'], summary['count']) == (1, 7, 1)
            assert payload['accounts'][0]['available'] == 1
            assert payload['accounts'][0]['low'] == 42
            assert payload['health']['at'] is None and payload['probes'] == []
            assert payload['models'][0]['model'] == 'sample-model'
    html = (DASH / 'index.html').read_text(encoding='utf-8')
    entry = (DASH / 'entry.js').read_text(encoding='utf-8')
    for needle in ('data-days="1"', 'data-days="7"', 'data-days="14"', 'relay-refresh', 'relay-data', 'relay-error', 'relay-close'):
        assert needle in html, f'missing dashboard contract {needle}'
    assert 'e.origin!==location.origin' in entry and 'e.source!==frame.contentWindow' in entry
    assert "[1,7,14].includes(days)" in entry
    print('Dashboard fixture, time ranges and message-origin contract passed')


def check_secrets():
    listing = subprocess.check_output(['git', 'ls-files', '-z', '--', 'scripts/relay-dashboard',
                                       'scripts/windows-codearts-callback.mjs',
                                       'scripts/compose.relay.yaml'], cwd=ROOT)
    files = [x for x in listing.decode('utf-8').split('\0') if x]
    assert files, 'No tracked customization files found'
    forbidden = {'.env', 'account.key', 'one-api.db', 'agent2api.db'}
    patterns = [re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
                re.compile(rb'\bsk-[A-Za-z0-9_-]{24,}\b'),
                re.compile(rb'\bgh[pousr]_[A-Za-z0-9]{30,}\b')]
    for name in files:
        path = ROOT / name
        assert path.name not in forbidden and path.suffix.lower() not in {'.pem', '.p12', '.pfx', '.db', '.sqlite', '.pyc'}, name
        assert '/runtime/' not in '/' + name, name
        content = path.read_bytes()
        assert not any(pattern.search(content) for pattern in patterns), f'Possible secret in {name}'
    print(f'Sensitive file and token scan passed for {len(files)} tracked files')


def main():
    run(['node', '--test', 'scripts/windows-codearts-callback.test.mjs'])
    run([sys.executable, '-B', 'scripts/relay-dashboard/cloud-codearts-callback.test.py'])
    check_dashboard()
    env = dict(os.environ, SESSION_SECRET='ci-session-placeholder',
               A2_ADMIN_PASSWORD='ci-password-placeholder', A2_MANAGEMENT_KEY='ci-key-placeholder',
               COMPOSE_DISABLE_ENV_FILE='1')
    run(['docker', 'compose', '-f', 'scripts/compose.relay.yaml', 'config', '-q'], env)
    check_secrets()
    print('Relay acceptance checks passed')


if __name__ == '__main__':
    main()
