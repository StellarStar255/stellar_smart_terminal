"""Exercise replacement on a private copy of an actual frozen application."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import session_host as host


def check(root, exe, previous=None):
    os.environ['STELLAR_SESSION_HOME'] = str(root / 'state')
    os.environ['STELLAR_DATA_DIR'] = str(root / 'prefs')
    source = exe.parents[2] if sys.platform == 'darwin' else exe.parent
    target = root / source.name
    installed = target / exe.relative_to(source)
    old = source
    if previous:
        old = previous.parents[2] if sys.platform == 'darwin' else previous.parent
    shutil.copytree(old, target, symlinks=True)
    with patch.object(sys, 'executable', str(installed)), patch.object(sys, 'frozen', True, create=True):
        runtime = host.runtime()
    client = host.ManagedBackend(title='Orchard', tray=False)
    sid = client.sid
    try:
        cmd = [sys.executable, '-u', '-c', 'print("before");input();print("after");input()']
        with patch.object(host, 'runtime', return_value=runtime):
            assert client.start(cmd, str(root), 80, 24), client.start_error
        pid = client._child_pid
        client.listen()
        client.stop(detach=True)
        until = time.monotonic() + 10
        while host.request(sid, 'status')['attached'] or 'before' not in ''.join(host.request(sid, 'preview')['lines']):
            assert time.monotonic() < until
            time.sleep(.1)
        target.rename(root / 'previous')
        assert host.request(sid, 'status')['pid'] == pid
        shutil.copytree(source, target, symlinks=True)
        subprocess.run([str(installed), '--session-probe', sid], check=True, timeout=30)
        client = host.ManagedBackend(sid=sid)
        assert client.start([], str(root), 80, 24), client.start_error
        assert client._child_pid == pid
        client.listen()
        assert client.write(b'go\r')
        until = time.monotonic() + 10
        while 'after' not in ''.join(host.request(sid, 'preview')['lines']):
            assert time.monotonic() < until
            time.sleep(.1)
    finally:
        client.stop()
        until = time.monotonic() + 22
        while host.credential(sid).exists():
            assert time.monotonic() < until
            try:
                host.request(sid, 'end')
            except host.ERRORS:
                pass
            time.sleep(.1)
        time.sleep(.5)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory), *(Path(path).resolve(strict=True) for path in sys.argv[1:]))
    print('Packaged host survived replacement, probe and bidirectional reattach.')
