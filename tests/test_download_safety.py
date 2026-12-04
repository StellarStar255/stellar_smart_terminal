from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ssh_session import SSHSession, HostConfig


@pytest.mark.parametrize('method', ['download', 'download_with_progress'])
@pytest.mark.parametrize('failure', [False, True])
def test_sftp_download_preserves_existing_part_and_destination(tmp_path, method, failure):
    local = tmp_path / 'download.bin'
    part = Path(str(local) + '.part')
    local.write_bytes(b'original')
    part.write_bytes(b'unrelated partial download')

    class SFTP:
        def stat(self, remote):
            return SimpleNamespace(st_size=8, st_mtime=123)

        def getfo(self, remote, stream, callback=None):
            assert remote == '/remote.bin'
            stream.write(b'new data')
            if failure:
                raise RuntimeError('transfer interrupted')
            if callback:
                callback(8, 8)

    session = SSHSession(HostConfig(alias='test', hostname='test'))
    session._sftp = SFTP()
    try:
        if failure:
            with pytest.raises(RuntimeError, match='interrupted'):
                getattr(session, method)('/remote.bin', str(local))
        else:
            getattr(session, method)('/remote.bin', str(local))
        assert local.read_bytes() == (b'original' if failure else b'new data')
        assert part.read_bytes() == b'unrelated partial download'
        assert sorted(p.name for p in tmp_path.iterdir()) == ['download.bin', 'download.bin.part']
    finally:
        session._executor.shutdown()


def test_sftp_local_publication_failure_preserves_original(tmp_path):
    local = tmp_path / 'file'
    local.write_bytes(b'original')
    session = SSHSession(HostConfig(alias='test', hostname='test'))
    session._sftp = SimpleNamespace(stat=lambda p: SimpleNamespace(st_size=3),
                                   getfo=lambda p, f, callback=None: f.write(b'new'))
    try:
        with patch('file_persistence.os.replace', side_effect=PermissionError('denied')):
            with pytest.raises(PermissionError):
                session.download('/file', str(local))
        assert local.read_bytes() == b'original'
        assert list(tmp_path.iterdir()) == [local]
    finally:
        session._executor.shutdown()

@pytest.mark.parametrize('existing', [True, False])
@pytest.mark.parametrize('expected, payload', [(100, b'short'), (0, b'extra'), (8, b'')])
def test_sftp_rejects_wrong_length_after_clean_eof(tmp_path, existing, expected, payload):
    target = tmp_path / 'atlas.bin'
    if existing:
        target.write_bytes(b'previous')

    def receive(remote, stream, callback=None):
        stream.write(payload)
        assert target.exists() == existing
        if existing:
            assert target.read_bytes() == b'previous'
        assert len(list(tmp_path.glob('.stellar-download-*.tmp'))) == 1
        return len(payload)

    session = SSHSession(HostConfig(alias='test', hostname='test'))
    session._sftp = SimpleNamespace(stat=lambda _: SimpleNamespace(st_size=expected), getfo=receive)
    try:
        with pytest.raises(RuntimeError) as failed:
            session.download('/atlas.bin', str(target))
        assert str(expected) in str(failed.value) and str(len(payload)) in str(failed.value)
        assert target.exists() == existing
        if existing:
            assert target.read_bytes() == b'previous'
        assert not list(tmp_path.glob('*.tmp'))
    finally:
        session._executor.shutdown()


@pytest.mark.parametrize('restore_fails', [False, True])
def test_failed_directory_publication_retains_the_previous_contents(tmp_path, monkeypatch, restore_fails):
    import os
    import explorer_common
    from ssh_session import RemoteEntry

    target = tmp_path / 'atlas'
    target.mkdir()
    (target / 'legend.txt').write_text('previous')
    sess = SimpleNamespace(listdir=lambda *args, **kwargs: [])
    entry = RemoteEntry('atlas', '/atlas', True)
    rename = os.rename

    def fail_commit(source, dest):
        if Path(source).name == 'incoming':
            raise PermissionError('destination locked')
        if restore_fails and Path(source).name == 'previous':
            raise PermissionError('restore denied')
        rename(source, dest)

    monkeypatch.setattr(explorer_common.os, 'rename', fail_commit)
    if restore_fails:
        with pytest.raises(RuntimeError) as failure:
            explorer_common.download_staged_entry(sess, entry, str(target), 'overwrite')
        backup, = tmp_path.glob('.stellar-download-*.tmp/previous')
        assert str(backup) in str(failure.value)
        assert (backup / 'legend.txt').read_text() == 'previous'
    else:
        with pytest.raises(PermissionError, match='destination locked'):
            explorer_common.download_staged_entry(sess, entry, str(target), 'overwrite')
        assert (target / 'legend.txt').read_text() == 'previous'
        assert list(tmp_path.iterdir()) == [target]
