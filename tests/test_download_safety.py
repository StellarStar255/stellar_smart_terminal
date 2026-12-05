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


@pytest.mark.parametrize("directory", [False, True])
def test_unconfirmed_download_refuses_competing_destination(tmp_path, monkeypatch, directory):
    import explorer_common
    from ssh_session import RemoteEntry

    target = tmp_path / "cloud"
    entry = RemoteEntry("cloud", "/cloud", directory)
    session = SimpleNamespace(download=lambda remote, local: Path(local).write_bytes(b"remote"),
                              listdir=lambda *args, **kwargs: [])
    # The last existence check saw an empty slot, then another writer claimed it.
    if directory:
        target.mkdir()
    else:
        target.write_bytes(b"concurrent")
    lexists = explorer_common.os.path.lexists
    monkeypatch.setattr(explorer_common.os.path, "lexists",
                        lambda path: False if Path(path) == target else lexists(path))
    with pytest.raises(FileExistsError):
        explorer_common.download_staged_entry(session, entry, str(target))
    assert list(tmp_path.iterdir()) == [target]
    if not directory:
        assert target.read_bytes() == b"concurrent"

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
    import explorer_common
    from ssh_session import RemoteEntry

    target = tmp_path / 'atlas'
    target.mkdir()
    (target / 'legend.txt').write_text('previous')
    sess = SimpleNamespace(listdir=lambda *args, **kwargs: [])
    entry = RemoteEntry('atlas', '/atlas', True)
    rename = explorer_common.rename_new_entry

    def fail_commit(source, dest):
        if Path(source).name == 'incoming':
            raise PermissionError('destination locked')
        if restore_fails and Path(source).name == 'previous':
            raise PermissionError('restore denied')
        rename(source, dest)

    monkeypatch.setattr(explorer_common, 'rename_new_entry', fail_commit)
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


@pytest.mark.parametrize("arrival", ["incoming", "previous"])
def test_directory_replacement_preserves_concurrent_writer_and_backup(tmp_path, monkeypatch, arrival):
    import explorer_common
    from ssh_session import RemoteEntry

    target = tmp_path / "charts"
    target.mkdir()
    (target / "old.txt").write_bytes(b"original")
    session = SimpleNamespace(listdir=lambda *args, **kwargs: [])
    rename = explorer_common.rename_new_entry

    def competing_directory(source, dest):
        if Path(source).name == arrival:
            target.mkdir()
        elif Path(source).name == "incoming":
            raise PermissionError("transfer cannot be published")
        rename(source, dest)

    monkeypatch.setattr(explorer_common, "rename_new_entry", competing_directory)
    entry = RemoteEntry("charts", "/charts", True)
    with pytest.raises(RuntimeError) as failed:
        explorer_common.download_staged_entry(session, entry, str(target), "overwrite")
    assert target.is_dir() and not list(target.iterdir())
    backup, = tmp_path.glob(".stellar-download-*.tmp/previous")
    assert str(backup) in str(failed.value)
    assert (backup / "old.txt").read_bytes() == b"original"


@pytest.mark.parametrize('directory', [False, True])
def test_keep_both_if_competing_writer_publishes_at_commit(tmp_path, monkeypatch, directory):
    import explorer_common
    from ssh_session import RemoteEntry

    entry = RemoteEntry('forecast.csv', '/forecast.csv', directory)
    target = tmp_path / entry.name
    sess = SimpleNamespace(download=lambda remote, local: Path(local).write_bytes(b'remote'),
                           listdir=lambda *args, **kwargs: [])
    publish = explorer_common.publish_new_entry

    def compete(source, dest, *, directory):
        if Path(dest) == target:
            if directory:
                target.mkdir()
            else:
                target.write_bytes(b'local')
        publish(source, dest, directory=directory)

    monkeypatch.setattr(explorer_common, 'publish_new_entry', compete)
    saved = explorer_common.download_staged_entry(sess, entry, str(target), 'keep')
    assert Path(saved) == tmp_path / 'forecast (1).csv'
    if directory:
        assert target.is_dir() and Path(saved).is_dir()
    else:
        assert target.read_bytes() == b'local'
        assert Path(saved).read_bytes() == b'remote'
    assert not list(tmp_path.glob('.stellar-download-*'))


@pytest.mark.parametrize("native_rename", [True, False])
@pytest.mark.parametrize("directory", [False, True])
def test_volume_without_hard_links_publishes_without_overwrite(tmp_path, monkeypatch, native_rename, directory):
    import ctypes
    import errno
    import os
    from file_persistence import publish_new_entry

    source = tmp_path / 'incoming'
    target = tmp_path / 'chart'
    if directory:
        source.mkdir()
        (source / 'payload').write_bytes(b'new')
        target.mkdir()
    else:
        source.write_bytes(b'new')
        target.write_bytes(b'previous')

    def unsupported(*args):
        raise OSError(errno.ENOTSUP, 'hard links unavailable')

    monkeypatch.setattr(os, 'link', unsupported)
    if not native_rename and os.name != 'nt':
        def unsupported_rename(*args):
            ctypes.set_errno(errno.ENOTSUP)
            return -1
        libc = SimpleNamespace(renamex_np=unsupported_rename, renameat2=unsupported_rename)
        monkeypatch.setattr(ctypes, 'CDLL', lambda *args, **kwargs: libc)
    with pytest.raises(FileExistsError):
        publish_new_entry(source, target, directory=directory)
    if directory:
        assert list(target.iterdir()) == []
    else:
        assert target.read_bytes() == b'previous'
    output = tmp_path / 'second chart'
    publish_new_entry(source, output, directory=directory)
    assert (output / 'payload' if directory else output).read_bytes() == b'new'


@pytest.mark.parametrize("directory", [False, True])
def test_keeps_number_and_extension_at_filename_limit(tmp_path, directory):
    from explorer_common import download_staged_entry
    from ssh_session import RemoteEntry

    # This ASCII component fits on APFS, NTFS and common Linux filesystems.
    stem = "s" * 251
    target = tmp_path / (stem + ".bin")
    target.write_bytes(b"old")
    sess = SimpleNamespace(download=lambda remote, local: Path(local).write_bytes(b"new"),
                           listdir=lambda *args, **kwargs: [])
    entry = RemoteEntry(target.name, "/map", directory)
    for n in range(1, 12):
        saved = Path(download_staged_entry(sess, entry, str(target), "keep"))
        suffix = f" ({n})"
        assert saved.name == stem[:-len(suffix)] + suffix + ".bin"
        if directory:
            assert saved.is_dir()
        else:
            assert saved.read_bytes() == b"new"
    assert target.read_bytes() == b"old"
    assert not list(tmp_path.glob(".stellar-download-*"))


@pytest.mark.parametrize('stem, should_shorten', [('x' * 124 + '🌱' * 63, True), ('atlas', False)])
def test_numbered_copy_only_retries_windows_invalid_name_for_long_components(tmp_path, monkeypatch,
                                                                              stem, should_shorten):
    import explorer_common

    # Use a synthetic volume so the test can exercise UTF-16 limits on POSIX too.
    target = tmp_path / (stem + '.bin')
    publish_error = OSError('invalid name')
    publish_error.winerror = 123
    monkeypatch.setattr(explorer_common.os.path, 'lexists', lambda path: Path(path) == target)
    def publish(source, dest, *, directory):
        if not should_shorten or len(Path(dest).name.encode('utf-16-le')) > 510:
            raise publish_error
    monkeypatch.setattr(explorer_common, 'publish_new_entry', publish)
    if should_shorten:
        saved = explorer_common._publish_download_copy('incoming', str(target), False)
        assert Path(saved).name == stem[:-2] + ' (1).bin'
    else:
        with pytest.raises(OSError) as error:
            explorer_common._publish_download_copy('incoming', str(target), False)
        assert error.value is publish_error
