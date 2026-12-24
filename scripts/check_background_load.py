"""Exercise real PTYs and fresh client processes in a disposable registry."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import session_host as host  # noqa: E402


def reconnect(root, identities):
    rows = list(host.sessions('metrics'))
    assert {r['id'] for r in rows} == set(identities)
    for row in rows:
        assert row['pid'] == identities[row['id']]
        args = dict(ttl=7200, extend=True, lease=row['lease'], expected=row['deadline'])
        for _ in range(2):
            renewed = host.request(row['id'], 'renew', **args)
            assert renewed['deadline'] == row['deadline'] + 7200
        backend = host.ManagedBackend(sid=row['id'], lease=row['lease'], tray=False)
        assert backend.start([], root, 80, 24), backend.start_error
        try:
            assert backend._child_pid == row['pid']
            assert 'Ready' in str(host.request(row['id'], 'preview'))
        finally:
            backend.stop(detach=True)


def wait_for(check):
    until = time.monotonic() + 20
    while not check():
        if time.monotonic() >= until:
            raise TimeoutError('Background transition timed out')
        time.sleep(.1)


def run(root):
    import psutil
    os.environ.update(STELLAR_SESSION_HOME=str(Path(root) / 'hosts'), STELLAR_DATA_DIR=root)
    identities = {}
    children = []
    try:
        for count in (10, 30, 50):
            while len(identities) < count:
                backend = host.ManagedBackend(title='Orchard', ttl=1800, tray=False)
                cmd = [sys.executable, '-u', '-c', 'print("Ready");input()']
                assert backend.start(cmd, root, 80, 24), backend.start_error
                try:
                    identities[backend.sid] = backend._child_pid
                    children.append(psutil.Process(backend._child_pid))
                    wait_for(lambda: 'Ready' in str(host.request(backend.sid, 'preview')))
                finally:
                    backend.stop(detach=True)
            def ready():
                rows = list(host.sessions('metrics'))
                return len(rows) == count and all(not r.get('attached', True) and r.get('pid') == identities[r['id']]
                                                  for r in rows)
            wait_for(ready)
            samples = []
            for _ in range(3):
                start = time.monotonic()
                assert ready()
                samples.append(round(1000 * (time.monotonic() - start)))
                subprocess.run([sys.executable, __file__, '--reconnect'], cwd=root,
                               input=json.dumps(identities), text=True, check=True, timeout=90)
                wait_for(ready)
            print(count, 'sessions, scan ms', samples, flush=True)
    finally:
        def stop(sid):
            try:
                row = host.request(sid, 'metrics')
                if not row['attached']:
                    host.request(sid, 'end', **host.end_args(row))
            except host.ERRORS:
                pass
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(stop, identities))
        wait_for(lambda: not list(host.directory().glob('*.key')) and all(not p.is_running() for p in children))
        print('Verified cleanup', len(children), flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--reconnect']:
        reconnect(os.getcwd(), json.load(sys.stdin))
    else:
        with tempfile.TemporaryDirectory() as root:
            run(root)
